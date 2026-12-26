import sys
import os
import time
import unittest
from unittest.mock import patch, MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import core.network_checker as nc
from core.portal_solver import PortalSolver
from core.portals.awing import AwingPortal
from core.portals.base import BasePortal
from core.portals.generic import GenericPortal
from core.portals.wimesh_spa import aes_cbc_decrypt, rsa_oaep_decrypt, decrypt_wimesh_config, _parse_wifi_info_json, resolve_wimesh_spa_redirect
import core.updater as updater
import main as app_main


class FakeResp:
    def __init__(self, status_code, text="", headers=None, url="http://example.com"):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}
        self.url = url
        self.encoding = "utf-8"


class FakeStrategy(BasePortal):
    name = "FakePortal"

    def __init__(self, http_ok=False):
        self.http_ok = http_ok

    def match(self, url, html=""):
        return True

    def solve_http(self, session, portal_url, html):
        if self.http_ok:
            return {"success": True, "message": "HTTP ok"}
        return None

    def get_browser_script(self):
        return "({status: 'searching'})"


class TestNetworkChecker(unittest.TestCase):
    def test_parse_vietnamese_disconnected_vs_connected(self):
        out_dis = """
        Tên                   : Wi-Fi
        Trạng thái            : Đã ngắt kết nối
        """
        info = nc._parse_wifi_interfaces(out_dis)
        self.assertFalse(info["connected"])

        out_multi = """
        Name                   : Wi-Fi 2
        State                  : disconnected

        Name                   : Wi-Fi
        State                  : connected
        SSID                   : P605 5G
        AP BSSID               : c4:2c:7b:4b:1c:32
        Signal                 : 80%
        """
        info2 = nc._parse_wifi_interfaces(out_multi)
        self.assertTrue(info2["connected"])
        self.assertEqual(info2["ssid"], "P605 5G")
        self.assertEqual(info2["bssid"], "c4:2c:7b:4b:1c:32")

    def test_check_captive_portal_fallback_when_ncsi_times_out(self):
        def fake_get(url, **kwargs):
            if "msftconnecttest" in url:
                raise TimeoutError("NCSI timeout")
            if "gstatic" in url:
                return FakeResp(204)
            raise AssertionError(f"Unexpected url: {url}")

        with patch.object(nc.requests, "get", side_effect=fake_get):
            cap = nc.check_captive_portal()
            self.assertTrue(cap["has_internet"])
            self.assertFalse(cap["is_captive"])

    def test_check_captive_portal_detects_redirect_not_online(self):
        def fake_get(url, **kwargs):
            return FakeResp(302, headers={"Location": "http://10.0.0.1/login"})

        with patch.object(nc.requests, "get", side_effect=fake_get):
            cap = nc.check_captive_portal()
            self.assertFalse(cap["has_internet"])
            self.assertTrue(cap["is_captive"])
            self.assertEqual(cap["portal_url"], "http://10.0.0.1/login")

    def test_switch_candidates_prioritize_saved_over_open_and_exclude_failed(self):
        nets = [
            {"ssid": "FreeWifi", "auth": "Open", "encryption": "None", "signal": 95},
            {"ssid": "SavedOpen", "auth": "Open", "encryption": "None", "signal": 92},
            {"ssid": "MySavedWifi", "auth": "WPA2-Personal", "encryption": "CCMP", "signal": 60},
            {"ssid": "FailedWifi", "auth": "WPA2-Personal", "encryption": "CCMP", "signal": 99},
        ]
        cands = nc.get_switch_candidates(
            networks=nets,
            known_profiles={"MySavedWifi", "SavedOpen", "FailedWifi"},
            excluded_ssids={"failedwifi"},
        )
        self.assertEqual([c["ssid"] for c in cands], ["MySavedWifi", "SavedOpen", "FreeWifi"])


class TestPortalSolverConcurrent(unittest.TestCase):
    def test_http_wins_first_logs_clearly(self):
        logs = []
        solver = PortalSolver(log_callback=lambda m, t="info": logs.append((t, m)))
        with patch("core.portal_solver.find_system_browser", return_value="msedge.exe"), \
             patch("core.portal_solver.get_wifi_info", return_value={"connected": True, "ssid": "TestNet"}), \
             patch("core.portal_solver.config.increment_logins"), \
             patch.object(solver, "verify_internet", return_value=True), \
             patch.object(solver, "_solve_with_browser", side_effect=lambda *a, **kw: (time.sleep(0.5), {"success": True})[1]):
            res = solver._solve_concurrent(MagicMock(), "http://portal.local", "", FakeStrategy(http_ok=True))

        self.assertTrue(res["success"])
        self.assertEqual(res["via"], "HTTP")
        self.assertIn("(HTTP)", res["message"])

    def test_browser_wins_first_logs_clearly(self):
        logs = []
        solver = PortalSolver(log_callback=lambda m, t="info": logs.append((t, m)))
        with patch("core.portal_solver.find_system_browser", return_value="msedge.exe"), \
             patch("core.portal_solver.get_wifi_info", return_value={"connected": True, "ssid": "TestNet"}), \
             patch("core.portal_solver.config.increment_logins"), \
             patch.object(solver, "verify_internet", return_value=False), \
             patch.object(solver, "_solve_with_browser", return_value={"success": True}):
            res = solver._solve_concurrent(MagicMock(), "http://portal.local", "", FakeStrategy(http_ok=False))

        self.assertTrue(res["success"])
        self.assertEqual(res["via"], "Trình duyệt")
        self.assertIn("(Trình duyệt)", res["message"])


class TestSwitchGuard(unittest.TestCase):
    def test_scan_aborts_when_internet_already_connected(self):
        dummy = app_main.AutoWifiApp.__new__(app_main.AutoWifiApp)
        dummy.is_running = True
        dummy.is_logging_in = False
        dummy._is_connecting_open = False
        dummy._failed_open_ssids = {}
        dummy.main_window = MagicMock()
        dummy.tray = MagicMock()

        with patch.object(app_main, "check_internet_fast", return_value=True), \
             patch.object(app_main, "connect_to_wifi") as mock_conn:
            dummy._scan_and_connect_open_portal(allow_when_connected=True)
            mock_conn.assert_not_called()

    def test_perform_login_switches_after_max_attempts(self):
        dummy = app_main.AutoWifiApp.__new__(app_main.AutoWifiApp)
        dummy.is_running = True
        dummy.is_logging_in = False
        dummy._is_connecting_open = False
        dummy._failed_open_ssids = {}
        dummy._portal_attempts = {}
        dummy._offline_streak = 0
        dummy.last_attempt_time = 0
        dummy.last_scan_attempt_time = 0
        dummy.main_window = MagicMock()
        dummy.tray = MagicMock()
        dummy.solver = MagicMock()
        dummy.solver.solve.return_value = {"success": False, "message": "fail"}

        with patch.object(app_main, "check_captive_portal", return_value={"has_internet": False, "is_captive": True, "portal_url": "http://x"}), \
             patch.object(app_main, "get_wifi_info", return_value={"connected": True, "ssid": "BadPortal"}), \
             patch.object(app_main, "check_internet_fast", return_value=False), \
             patch.object(app_main.threading, "Thread") as mock_thread:
            dummy._perform_login("http://x")
            self.assertEqual(dummy._portal_attempts.get("badportal"), 1)
            self.assertNotIn("badportal", dummy._failed_open_ssids)
            mock_thread.assert_not_called()

            dummy._perform_login("http://x")
            self.assertIn("badportal", dummy._failed_open_ssids)
            mock_thread.assert_called_once()


class TestAwingSpaHttp(unittest.TestCase):
    def test_awing_redirect_form_plus_spa_verifyurl_mikrotik(self):
        gateway_html = (
            '<form name="redirect" action="http://v1.awingconnect.vn/Login?mac=AA" method="post">'
            '<input type="hidden" name="ip" value="10.0.0.5">'
            '</form>'
        )
        authen_form = (
            '<form id="frmLogin" action="http://186.186.0.1/login" method="post">'
            '<input type="hidden" name="username" value="awing_ktx">'
            '<input type="hidden" name="password" value="secret">'
            '<input type="hidden" name="dst" value="http://v1.awingconnect.vn/Success">'
            '</form>'
        )
        posted = []

        class FakeSession:
            def get(self, url, **kw):
                return FakeResp(200, "<html></html>", url=url)

            def post(self, url, data=None, json=None, **kw):
                posted.append((url, data, json))
                if "/Login" in url:
                    return FakeResp(200, "<html><script>awingStateMachine</script></html>", url="http://v1.awingconnect.vn/Login?mac=AA")
                if "/Home/VerifyUrl" in url:
                    r = FakeResp(200, "", url=url)
                    r.ok = True
                    r.json = lambda: {"captiveContext": {"contentAuthenForm": authen_form, "campaignData": {"campaignId": -1}}}
                    return r
                if "/Analytic/Send" in url:
                    return FakeResp(200, "{}", url=url)
                return FakeResp(200, "OK", url=url)

        res = AwingPortal().solve_http(FakeSession(), "http://186.186.0.1/login", gateway_html)
        self.assertIsNotNone(res)
        self.assertTrue(res["success"])
        self.assertEqual(posted[-1][0], "http://186.186.0.1/login")
        self.assertEqual(posted[-1][1]["username"], "awing_ktx")

    def test_iwifipro_wimesh_ktx_http_from_multiform_gateway(self):
        gateway_html = (
            '<form name="sendin" action="http://186.186.0.1/login" method="post"></form>'
            '<form name="redirect" action="https://wimesh.iwifipro.vn/mikrotik/?link-login-only=http://186.186.0.1/login" method="post">'
            '<input type="hidden" name="ip" value="186.186.15.65">'
            '</form>'
        )
        iwifi_html = (
            "<script>var type_ap = 'mikrotik'; var username = 'swf1h'; var password = 'swf1h';</script>"
        )
        posted = []

        class FakeSession:
            def get(self, url, **kw):
                return FakeResp(200, "<html></html>", url=url)

            def post(self, url, data=None, json=None, **kw):
                posted.append((url, data))
                if "iwifipro.vn" in url:
                    return FakeResp(200, iwifi_html, url=url)
                return FakeResp(200, "OK", url=url)

        res = AwingPortal().solve_http(FakeSession(), "http://186.186.0.1/login", gateway_html)
        self.assertIsNotNone(res)
        self.assertTrue(res["success"])
        self.assertEqual(posted[-1][0], "http://186.186.0.1/login")
        self.assertEqual(posted[-1][1]["username"], "swf1h")
        self.assertEqual(posted[-1][1]["password"], "swf1h")


class TestSolverModes(unittest.TestCase):
    def test_http_only_never_launches_browser(self):
        solver = PortalSolver(log_callback=lambda *a, **kw: None)
        with patch("core.portal_solver.config.get", side_effect=lambda k, d=None: "http_only" if k == "solver_mode" else d), \
             patch("core.portal_solver.find_portal_strategy", return_value=FakeStrategy(http_ok=False)), \
             patch("core.portal_solver.requests.Session") as mock_sess, \
             patch.object(solver, "verify_internet", return_value=False), \
             patch.object(solver, "_solve_with_browser") as mock_browser:
            mock_sess.return_value.get.return_value = FakeResp(200, "<html></html>", url="http://portal.local")
            res = solver.solve("http://portal.local")
        self.assertFalse(res["success"])
        mock_browser.assert_not_called()

    def test_browser_only_skips_http(self):
        solver = PortalSolver(log_callback=lambda *a, **kw: None)
        with patch("core.portal_solver.config.get", side_effect=lambda k, d=None: "browser_only" if k == "solver_mode" else d), \
             patch("core.portal_solver.find_portal_strategy", return_value=FakeStrategy(http_ok=True)), \
             patch("core.portal_solver.find_system_browser", return_value="msedge.exe"), \
             patch("core.portal_solver.get_wifi_info", return_value={"connected": True, "ssid": "TestNet"}), \
             patch("core.portal_solver.config.increment_logins"), \
             patch("core.portal_solver.requests.Session") as mock_sess, \
             patch.object(solver, "verify_internet", return_value=False), \
             patch.object(solver, "_run_http") as mock_http, \
             patch.object(solver, "_solve_with_browser", return_value={"success": True}):
            mock_sess.return_value.get.return_value = FakeResp(200, "<html></html>", url="http://portal.local")
            res = solver.solve("http://portal.local")
        self.assertTrue(res["success"])
        self.assertEqual(res["via"], "Trình duyệt")
        mock_http.assert_not_called()

    def test_http_then_browser_falls_back_when_http_fails(self):
        solver = PortalSolver(log_callback=lambda *a, **kw: None)
        with patch("core.portal_solver.config.get", side_effect=lambda k, d=None: "http_then_browser" if k == "solver_mode" else d), \
             patch("core.portal_solver.find_portal_strategy", return_value=FakeStrategy(http_ok=False)), \
             patch("core.portal_solver.find_system_browser", return_value="msedge.exe"), \
             patch("core.portal_solver.get_wifi_info", return_value={"connected": True, "ssid": "TestNet"}), \
             patch("core.portal_solver.config.increment_logins"), \
             patch("core.portal_solver.requests.Session") as mock_sess, \
             patch.object(solver, "verify_internet", return_value=False), \
             patch.object(solver, "_solve_with_browser", return_value={"success": True}) as mock_browser:
            mock_sess.return_value.get.return_value = FakeResp(200, "<html></html>", url="http://portal.local")
            res = solver.solve("http://portal.local")
        self.assertTrue(res["success"])
        mock_browser.assert_called_once()


class TestDebugMode(unittest.TestCase):
    def test_debug_helpers_respect_toggle(self):
        import tempfile
        import shutil
        import core.config as cfg
        tmp = tempfile.mkdtemp(prefix="dbg_test_")
        try:
            with patch.object(cfg, "get_app_dir", return_value=tmp), \
                 patch.object(cfg.config, "get", side_effect=lambda k, d=None: False if k == "debug_mode" else d):
                cfg.save_debug_artifact("sess1", "portal.html", "<html></html>")
                cfg.append_debug_log("hello")
                self.assertFalse(os.path.exists(os.path.join(tmp, "debug_logs")))

            with patch.object(cfg, "get_app_dir", return_value=tmp), \
                 patch.object(cfg.config, "get", side_effect=lambda k, d=None: True if k == "debug_mode" else d):
                cfg.save_debug_artifact("sess1", "portal.html", "<html>ok</html>")
                cfg.append_debug_log("line1")
                self.assertTrue(os.path.isfile(os.path.join(tmp, "debug_logs", "sess1", "portal.html")))
                self.assertTrue(os.path.isfile(os.path.join(tmp, "debug_logs", "autowifi.log")))
            sid = cfg.make_debug_session_id("Free Wi-MESH - Rescue / KTX")
            self.assertTrue(sid.startswith("Free_Wi-MESH_-_Rescue_KTX_"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestWimeshSpaCrypto(unittest.TestCase):
    def test_aes_128_cbc_nist_vector(self):
        # NIST SP 800-38A F.2.2 CBC-AES128.Decrypt (single block, unpadded check via raw block XOR or full PKCS7)
        key = bytes.fromhex("2b7e151628aed2a6abf7158809cf4f3c")
        iv = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
        ct = bytes.fromhex("7649abac8119b246cee98e9b12e9197d")
        expected_pt = bytes.fromhex("6bc1bee22e409f96e93d7e117393172a")
        self.assertEqual(aes_cbc_decrypt(ct, key, iv), expected_pt)

    def test_parse_wifi_info_js_object(self):
        html = '<script>const wifiInfo={identity:"PC-WIRE-EFG",mac:"14:AC:60:80:AE:07","link-login":"http://186.186.0.1/login",istrial:"yes"};</script>'
        parsed = _parse_wifi_info_json(html)
        self.assertEqual(parsed["identity"], "PC-WIRE-EFG")
        self.assertEqual(parsed["link-login"], "http://186.186.0.1/login")

    def test_resolve_wimesh_spa_redirect_handles_run_redirect_field(self):
        html = '<script src="/static/js/main.js"></script><script>const wifiInfo={identity:"PC-WIRE-EFG",mac:"14:AC:60:80:AE:07"};</script>'
        check_json = {"result": True, "data": {"run": "REDIRECT", "url": "http://v1.awingconnect.vn/login?serial=X"}}

        class FakeSession:
            def get(self, url, **kw):
                if "assets/config.json" in url:
                    r = FakeResp(200, "", url=url); r.ok = True; r.json = lambda: {"encryptedAesKey": "x", "encryptedConfig": "y", "iv": "z"}
                    return r
                if "build-info.json" in url:
                    r = FakeResp(404, "", url=url); r.ok = False
                    return r
                if "v1.awingconnect.vn" in url:
                    return FakeResp(200, "<html>AWING</html>", url=url)
                return FakeResp(200, "-----BEGIN PRIVATE KEY-----\nABC\n-----END PRIVATE KEY-----", url=url)

            def post(self, url, **kw):
                r = FakeResp(200, "", url=url); r.ok = True; r.json = lambda: check_json
                return r

        with patch("core.portals.wimesh_spa.decrypt_wimesh_config", return_value={"listServer": ["https://ex.login.net.vn"], "retryTimes": 1}):
            next_url, next_html, err = resolve_wimesh_spa_redirect(FakeSession(), "http://186.186.0.1/login", html)
        self.assertEqual(err, "")
        self.assertEqual(next_url, "http://v1.awingconnect.vn/login?serial=X")
        self.assertIn("AWING", next_html)

    def test_generic_portal_follows_meta_redirect_and_submits_form(self):
        redir_html = '<meta http-equiv="refresh" content="0;url=/agree">'
        form_html = '<form method="post" action="/auth"><input type="checkbox" name="accept"><button type="submit">Go</button></form>'
        calls = []

        class FakeSession:
            def get(self, url, **kw):
                calls.append(("GET", url))
                return FakeResp(200, form_html, url="http://hotel.local/agree")

            def post(self, url, data=None, **kw):
                calls.append(("POST", url, data))
                return FakeResp(200, "OK", url=url)

        res = GenericPortal().solve_http(FakeSession(), "http://hotel.local/start", redir_html)
        self.assertTrue(res and res["success"])
        self.assertEqual(calls[-1], ("POST", "http://hotel.local/auth", {"accept": "on"}))


class TestUpdater(unittest.TestCase):
    def test_version_compare_and_api_url(self):
        self.assertTrue(updater.is_newer_version("v1.2.1", "1.2.0"))
        self.assertTrue(updater.is_newer_version("1.3", "1.2.9"))
        self.assertFalse(updater.is_newer_version("v1.2.0", "1.2.0"))
        self.assertFalse(updater.is_newer_version("1.1.9", "1.2.0"))
        self.assertEqual(
            updater.get_latest_release_api_url("https://github.com/caocapdev/HCMUS-AutoWifi"),
            "https://api.github.com/repos/caocapdev/HCMUS-AutoWifi/releases/latest",
        )

    def test_check_github_update_states(self):
        newer = FakeResp(200, url="https://api.github.com")
        newer.json = lambda: {
            "tag_name": "v9.9.9",
            "html_url": "https://github.com/caocapdev/HCMUS-AutoWifi/releases/tag/v9.9.9",
            "body": "Fix things",
            "assets": [{"name": "HCMUS_AutoWifi.exe", "browser_download_url": "https://dl/HCMUS_AutoWifi.exe"}],
        }
        with patch("core.updater.requests.get", return_value=newer):
            info = updater.check_github_update()
        self.assertTrue(info["ok"])
        self.assertTrue(info["has_update"])
        self.assertEqual(info["latest_version"], "9.9.9")
        self.assertEqual(info["download_url"], "https://dl/HCMUS_AutoWifi.exe")

        same = FakeResp(200, url="https://api.github.com")
        same.json = lambda: {"tag_name": f"v{updater.APP_VERSION}", "assets": []}
        with patch("core.updater.requests.get", return_value=same):
            info = updater.check_github_update()
        self.assertTrue(info["ok"])
        self.assertFalse(info["has_update"])

        with patch("core.updater.requests.get", side_effect=OSError("offline")):
            err_info = updater.check_github_update()
        self.assertFalse(err_info["ok"])
        self.assertFalse(err_info["has_update"])

    def test_clean_updater_env_and_download_progress(self):
        import tempfile
        import shutil
        with patch.dict(os.environ, {"_MEIPASS2": "C:\\Temp\\_MEI999", "_PYI_ARCHIVE_FILE": "x", "TCL_LIBRARY": "y"}, clear=False):
            cleaned = updater._clean_updater_env()
        self.assertNotIn("_MEIPASS2", cleaned)
        self.assertNotIn("_PYI_ARCHIVE_FILE", cleaned)
        self.assertNotIn("TCL_LIBRARY", cleaned)
        self.assertEqual(cleaned.get("PYINSTALLER_RESET_ENVIRONMENT"), "1")

        tmp = tempfile.mkdtemp(prefix="upd_test_")
        fake_exe = os.path.join(tmp, "HCMUS_AutoWifi.exe")
        payload = b"MZ" + (b"0" * 2046)
        progress_events = []

        class StreamResp:
            headers = {"Content-Length": str(len(payload))}
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def raise_for_status(self): pass
            def iter_content(self, chunk_size=65536):
                yield payload[:1024]
                yield payload[1024:]

        try:
            with open(fake_exe, "wb") as f:
                f.write(b"MZold")
            with patch.object(updater.sys, "frozen", True, create=True), \
                 patch.object(updater.sys, "executable", fake_exe), \
                 patch("core.updater.requests.get", return_value=StreamResp()), \
                 patch("core.updater.subprocess.Popen") as mock_popen:
                res = updater.download_and_apply_update(
                    "https://dl/app.exe", "https://rel",
                    progress_cb=lambda pct, dl, tot: progress_events.append((pct, dl, tot))
                )
            self.assertTrue(res["ok"])
            self.assertTrue(res["restart"])
            self.assertEqual([p[0] for p in progress_events], [50, 100])
            mock_popen.assert_called_once()
            bat_path = mock_popen.call_args[0][0][2]
            with open(bat_path, "r", encoding="utf-8") as bf:
                bat_text = bf.read()
            self.assertIn('set "_MEIPASS2="', bat_text)
            self.assertIn('PYINSTALLER_RESET_ENVIRONMENT=1', bat_text)
            try:
                os.remove(bat_path)
            except OSError:
                pass
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestSettingsUi(unittest.TestCase):
    def test_combobox_wheel_does_not_change_value_and_update_options_exist(self):
        from ui.main_window import MainWindow
        with patch("ui.main_window.get_current_startup_mode", return_value="task"):
            win = MainWindow({})
        try:
            win.root.withdraw()
            before_startup = win.combo_startup.get()
            before_solver = win.combo_solver.get()
            win.combo_startup.event_generate("<MouseWheel>", delta=-120)
            win.combo_solver.event_generate("<MouseWheel>", delta=120)
            win.root.update_idletasks()
            self.assertEqual(win.combo_startup.get(), before_startup)
            self.assertEqual(win.combo_solver.get(), before_solver)
            self.assertIn("auto_check_updates", win.checkbox_vars)
            self.assertIn("auto_download_update", win.checkbox_vars)
            self.assertTrue(bool(win.combo_startup.bind("<MouseWheel>")))
            self.assertTrue(bool(win.combo_solver.bind("<MouseWheel>")))
        finally:
            win.root.destroy()


if __name__ == "__main__":
    unittest.main()
