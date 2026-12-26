import re
import urllib.parse
from typing import Optional, Dict, Any
import requests
from bs4 import BeautifulSoup
from core.config import config, save_debug_artifact, make_debug_session_id
from core.portals.base import BasePortal
from core.portals.wimesh_spa import resolve_wimesh_spa_redirect

class AwingPortal(BasePortal):
    """Strategy for AWING Connect Wi-Fi portals."""

    name = "AWING Connect"

    def match(self, url: str, html: str) -> bool:
        lower_url = url.lower()
        lower_html = html.lower()

        if any(d in lower_url for d in ["awingconnect.vn", "v1.awingconnect.vn", "awing.vn", "awing", "186.186."]):
            return True

        indicators = [
            "awingconnect.vn", "v1.awingconnect.vn", "v2.awingconnect.vn", "awing.vn",
            "powered by awing", "ads by awing", "free wi-fi | awing", "wi-fi miễn phí tài trợ bởi",
            "circle k wi-fi miễn phí", "tiếp tục để kết nối internet", "tiếp tục để kết nối",
            "186.186.", "awing-captive", "awingstatemachine", "awingcaptive", "frmlogin",
            'name="mikrotik"', 'name="extreme"', 'name="ciscomeraki"', "ciscomeraki",
            "awingconstants", "awingcaptiveutils", "hslogin.cgi", "network-auth.com",
        ]
        if any(ind in lower_html for ind in indicators):
            return True

        return 'name="username"' in lower_html and 'value="awing' in lower_html

    @staticmethod
    def _is_final_auth_form(form) -> bool:
        name = (form.get("name") or "").lower()
        fid = (form.get("id") or "").lower()
        action = (form.get("action") or "").lower()
        if fid == "frmlogin" or name in ("mikrotik", "extreme", "ciscomeraki"):
            return True
        if any(k in action for k in (":880/cgi-bin/hslogin.cgi", "network-auth.com", ":3990", "/logon", "/splash/grant")):
            return True
        u_in = form.find("input", {"name": "username"})
        return bool(u_in and "awing" in (u_in.get("value") or "").lower())

    @classmethod
    def _follow_html_redirects(cls, session: requests.Session, resp, headers: Optional[Dict[str, str]] = None, max_hops: int = 4):
        """Follow meta-refresh, JS location redirects, and router auto-submit redirect forms."""
        for _ in range(max_hops):
            if not resp or not getattr(resp, "text", None):
                break
            html, cur_url = resp.text, resp.url
            soup = BeautifulSoup(html, "html.parser")

            # 1. Auto-submit gateway redirect form (MikroTik often includes both sendin and redirect forms)
            redirected = False
            for form in soup.find_all("form"):
                if cls._is_final_auth_form(form):
                    continue
                action = (form.get("action") or "").strip()
                if not action:
                    continue
                next_url = urllib.parse.urljoin(cur_url, action)
                fname = (form.get("name") or "").lower()
                cur_host = urllib.parse.urlparse(cur_url).netloc
                next_host = urllib.parse.urlparse(next_url).netloc
                is_redirect_form = fname == "redirect" or (next_host and next_host != cur_host)
                if next_url != cur_url and is_redirect_form:
                    data = {inp.get("name"): inp.get("value", "") for inp in form.find_all("input") if inp.get("name")}
                    method = (form.get("method") or "post").lower()
                    try:
                        resp = session.get(next_url, params=data, headers=headers, timeout=3.5, allow_redirects=True) if method == "get" else session.post(next_url, data=data, headers=headers, timeout=3.5, allow_redirects=True)
                        redirected = True
                        break
                    except Exception as exc:
                        resp._redirect_error = f"redirect {method.upper()} {next_url} lỗi: {exc}"
                        return resp
            if redirected:
                continue

            # 2. Meta-refresh or JS location redirect
            redir = None
            meta = soup.find("meta", attrs={"http-equiv": re.compile(r"refresh", re.I)})
            if meta and meta.get("content"):
                m = re.search(r"""url\s*=\s*['"]?([^'">\s]+)""", meta["content"], re.I)
                if m:
                    redir = m.group(1).strip()
            if not redir:
                m = (
                    re.search(r"""(?:window\.|document\.|top\.|self\.)?location(?:\.href)?\s*=\s*['"]([^'"]+)['"]""", html, re.I)
                    or re.search(r"""location\.(?:replace|assign)\s*\(\s*['"]([^'"]+)['"]\s*\)""", html, re.I)
                )
                if m:
                    redir = m.group(1).strip()
            if not redir:
                iframe = soup.find("iframe", src=True)
                if iframe and iframe["src"].strip().startswith("http"):
                    redir = iframe["src"].strip()
            if not redir:
                for sc in soup.find_all("script"):
                    stxt = sc.string or sc.get_text() or ""
                    m_url = re.search(r"""https?://[^\s"'<>\\]+(?:awingconnect\.vn|awing\.vn|iwifipro\.vn)[^\s"'<>\\]*""", stxt, re.I)
                    if m_url:
                        redir = m_url.group(0).strip()
                        break
            if not redir:
                break
            try:
                next_url = urllib.parse.urljoin(cur_url, redir)
                if next_url == cur_url:
                    break
                resp = session.get(next_url, headers=headers, timeout=3.5, allow_redirects=True)
            except Exception as exc:
                resp._redirect_error = f"redirect GET {redir} lỗi: {exc}"
                break
        return resp

    @staticmethod
    def _fetch_awing_spa_form_html(session: requests.Session, portal_url: str, html: str) -> tuple[Optional[str], str]:
        """Emulates AWING SPA (`VerifyUrl` -> `GetCustomer` -> `GetCampaignHtml` -> `Analytic/Send`) to extract `#frmLogin`."""
        parsed = urllib.parse.urlparse(portal_url)
        if not parsed.netloc:
            return None, "URL portal thiếu domain"
        origin = f"{parsed.scheme}://{parsed.netloc}"
        is_awing_spa = any(k in portal_url.lower() or k in (html or "").lower() for k in ("awingconnect.vn", "awing.vn", "/home/verifyurl", "awingstatemachine"))
        if not is_awing_spa:
            return None, ""

        req_headers = {
            "Origin": origin,
            "Referer": portal_url,
            "X-Requested-With": "XMLHttpRequest",
        }
        try:
            r_verify = session.post(f"{origin}/Home/VerifyUrl", data="", headers=req_headers, timeout=3.5)
            if not r_verify.ok and parsed.query:
                r_verify = session.post(f"{origin}/Home/VerifyUrl?{parsed.query}", data="", headers=req_headers, timeout=3.5)
            if not r_verify.ok:
                return None, f"AWING VerifyUrl HTTP {r_verify.status_code} tại {portal_url}"
            ctx_dto = r_verify.json()
            if config.get("debug_mode", False):
                import json as _json
                dbg_id = getattr(session, "_debug_dir", None) or make_debug_session_id("awing")
                save_debug_artifact(dbg_id, "04_awing_verify_url.json", _json.dumps(ctx_dto, indent=2, ensure_ascii=False))
            captive_ctx = ctx_dto.get("captiveContext") or {}
            form_html = captive_ctx.get("contentAuthenForm") or ""

            if not form_html:
                try:
                    r_cust = session.post(f"{origin}/Content/GetCustomer", json=ctx_dto, headers=req_headers, timeout=3.0)
                    if r_cust.ok:
                        ctx_dto = r_cust.json()
                        captive_ctx = ctx_dto.get("captiveContext") or {}
                        form_html = captive_ctx.get("contentAuthenForm") or form_html
                except Exception:
                    pass

            if not form_html:
                campaign_data = captive_ctx.get("campaignData") or {}
                if campaign_data.get("campaignId") != -1:
                    r_camp = session.post(
                        f"{origin}/Content/GetCampaignHtml",
                        json={
                            "captiveContextDTO": ctx_dto,
                            "updateCustomerFlag": False,
                            "customer": captive_ctx.get("customer") or {},
                        },
                        headers=req_headers,
                        timeout=3.0,
                    )
                    if r_camp.ok:
                        ctx_dto = r_camp.json()
                        captive_ctx = ctx_dto.get("captiveContext") or {}
                        form_html = captive_ctx.get("contentAuthenForm") or ""
                    else:
                        return None, f"AWING GetCampaignHtml HTTP {r_camp.status_code}"

            if not form_html:
                return None, f"AWING không trả về contentAuthenForm tại {portal_url}"

            try:
                session.post(
                    f"{origin}/Analytic/Send",
                    json={"captiveContextDTO": ctx_dto, "analyticType": "Authentication", "viewIndex": 0},
                    headers=req_headers,
                    timeout=1.5,
                )
            except Exception:
                pass

            return form_html, ""
        except Exception as e:
            return None, f"Lỗi gọi AWING API: {e}"

    def solve_http(self, session: requests.Session, portal_url: str, html: str) -> Optional[Dict[str, Any]]:
        """Fast-path HTTP login for Extreme Networks, Cisco Meraki, MikroTik, and AWING SPA portals."""
        import time as _time

        parsed_url = urllib.parse.urlparse(portal_url)
        qs = urllib.parse.parse_qs(parsed_url.query, keep_blank_values=True)

        if not html:
            try:
                resp = session.get(portal_url, timeout=3.0, allow_redirects=True)
                portal_url, html = resp.url, resp.text
                parsed_url = urllib.parse.urlparse(portal_url)
                qs = urllib.parse.parse_qs(parsed_url.query, keep_blank_values=True)
            except Exception as e:
                return {"success": False, "message": f"Không tải được portal HTTP: {e}"}

        soup = BeautifulSoup(html, "html.parser") if html else None

        redir_err = ""
        # Follow gateway meta/JS/redirect-form hops (e.g. MikroTik router -> AWING SPA)
        if html:
            class _InitResp:
                def __init__(self, u, t):
                    self.url, self.text = u, t
            followed = self._follow_html_redirects(session, _InitResp(portal_url, html), max_hops=3)
            redir_err = getattr(followed, "_redirect_error", "")
            if followed and followed.url != portal_url:
                portal_url, html = followed.url, followed.text
                parsed_url = urllib.parse.urlparse(portal_url)
                qs = urllib.parse.parse_qs(parsed_url.query, keep_blank_values=True)
                soup = BeautifulSoup(html, "html.parser")

        # Resolve Wi-Mesh React gateway (`const wifiInfo=...`) to target AWING/iWifiPro URL
        wimesh_err = ""
        if html and "wifiInfo" in html:
            next_url, next_html, wimesh_err = resolve_wimesh_spa_redirect(session, portal_url, html)
            if next_url and next_html is not None:
                portal_url, html = next_url, next_html
                followed2 = self._follow_html_redirects(session, _InitResp(portal_url, html), max_hops=2)
                if followed2 and followed2.url != portal_url:
                    portal_url, html = followed2.url, followed2.text
                parsed_url = urllib.parse.urlparse(portal_url)
                qs = urllib.parse.parse_qs(parsed_url.query, keep_blank_values=True)
                soup = BeautifulSoup(html, "html.parser")

        spa_err = ""
        # If AWING SPA shell has no #frmLogin yet, call VerifyUrl / GetCampaignHtml APIs directly
        if not soup or not (soup.find("form", id="frmLogin") or soup.find("form", {"name": "mikrotik"}) or soup.find("form", {"name": "extreme"}) or soup.find("form", {"name": "ciscoMeraki"})):
            spa_form_html, spa_err = self._fetch_awing_spa_form_html(session, portal_url, html)
            if spa_form_html:
                soup = BeautifulSoup(spa_form_html, "html.parser")
                html = f"{html}\n{spa_form_html}"

        # 0. iWifiPro / S-WiFi (e.g. wimesh.iwifipro.vn for Wi-Mesh Rescue KTX)
        if html and any(k in portal_url.lower() or k in html.lower() for k in ("iwifipro", "swifi_login_hotspot", "type_ap = 'mikrotik'")):
            try:
                m_user = re.search(r"""var\s+username\s*=\s*['"]([^'"]+)['"]""", html) or re.search(r'"username"\s*:\s*"([^"]+)"', html)
                m_pass = re.search(r"""var\s+password\s*=\s*['"]([^'"]+)['"]""", html) or re.search(r'"password"\s*:\s*"([^"]+)"', html)
                login_action = (
                    qs.get("link-login-only", [None])[0]
                    or qs.get("login-link", [None])[0]
                )
                if not login_action:
                    srv = qs.get("server-address", [None])[0]
                    if srv:
                        login_action = f"http://{srv.split(':')[0]}/login"
                if not login_action:
                    m_ref = re.search(r"""var\s+referrer\s*=\s*['"]([^'"]+)['"]""", html)
                    if m_ref:
                        login_action = urllib.parse.urljoin(m_ref.group(1), "/login")

                if m_user and m_pass and login_action:
                    dst_url = qs.get("link-orig", [None])[0] or f"{parsed_url.scheme}://{parsed_url.netloc}/"
                    session.post(
                        urllib.parse.unquote(login_action),
                        data={
                            "username": m_user.group(1),
                            "password": m_pass.group(1),
                            "dst": dst_url,
                            "Submit": "",
                        },
                        timeout=3.5,
                    )
                    return {"success": True, "message": f"Gửi xác thực iWifiPro MikroTik HTTP: {m_user.group(1)}"}
            except Exception:
                pass

        # 1. Extreme Networks
        try:
            hs_server = qs.get("hs_server", [None])[0]
            qv = qs.get("Qv", [None])[0]
            if (not hs_server or not qv) and soup:
                form = soup.find("form", {"name": "extreme"})
                if form:
                    hs_in = form.find("input", {"name": "f_hs_server"})
                    qv_in = form.find("input", {"name": "f_Qv"})
                    hs_server = hs_in.get("value") if hs_in else hs_server
                    qv = qv_in.get("value") if qv_in else qv

            if hs_server and qv:
                post_data = {
                    "f_user": "awing120", "f_pass": "Awing120@2018",
                    "f_hs_server": hs_server, "f_curr_time": str(int(_time.time())), "f_Qv": qv,
                }
                action = f"http://{hs_server}:880/cgi-bin/hslogin.cgi"
                headers = {
                    "Origin": f"{parsed_url.scheme}://{parsed_url.netloc}" if parsed_url.netloc else "http://v1.awingconnect.vn",
                    "Referer": portal_url,
                    "Content-Type": "application/x-www-form-urlencoded",
                }
                session.post(action, data=post_data, headers=headers, timeout=3.5)
                return {"success": True, "message": f"Gửi xác thực Extreme Networks HTTP: {hs_server}"}
        except Exception:
            pass

        def _submit_form(form_el, fallback_action: str = "", defaults: Optional[Dict[str, str]] = None, extra_headers: Optional[Dict[str, str]] = None):
            act = form_el.get("action") or fallback_action
            if not act:
                return None
            if not act.startswith("http"):
                act = urllib.parse.urljoin(portal_url, act)
            fdata = {inp.get("name"): inp.get("value", "") for inp in form_el.find_all("input") if inp.get("name")}
            if defaults:
                for dk, dv in defaults.items():
                    fdata.setdefault(dk, dv)
            meth = (form_el.get("method") or "post").lower()
            hdrs = extra_headers or ({"Origin": f"{parsed_url.scheme}://{parsed_url.netloc}", "Referer": portal_url} if parsed_url.netloc else {"Referer": portal_url})
            r_sub = session.get(act, params=fdata, headers=hdrs, timeout=3.5) if meth == "get" else session.post(act, data=fdata, headers=hdrs, timeout=3.5)
            return r_sub, fdata

        # 2. Cisco Meraki (Sign-on & Click-Through Grant)
        try:
            direct_login = qs.get("login_url", [None])[0]
            base_grant = qs.get("base_grant_url", [None])[0]
            if html:
                if not direct_login:
                    m = re.search(r"""["']login_url["']\s*:\s*["']([^"']+)["']""", html) or re.search(r"""login_url=([^&"']+)""", html)
                    if m: direct_login = urllib.parse.unquote(m.group(1))
                if not base_grant:
                    m = re.search(r"""["']base_grant_url["']\s*:\s*["']([^"']+)["']""", html) or re.search(r"""base_grant_url=([^&"']+)""", html)
                    if m: base_grant = urllib.parse.unquote(m.group(1))

            origin = f"{parsed_url.scheme}://{parsed_url.netloc}" if parsed_url.netloc else "https://v2.awingconnect.vn"
            headers = {"Origin": origin, "Referer": portal_url}

            # 2a. Meraki Sign-on URL
            if direct_login and ("network-auth.com" in direct_login or "splash" in direct_login):
                r = session.post(direct_login, data={"success_url": "https://v2.awingconnect.vn/Success", "username": "awing60", "password": "Awing60@2018"}, headers=headers, timeout=3.5)
                self._follow_html_redirects(session, r, headers=headers)
                return {"success": True, "message": "Gửi xác thực Cisco Meraki HTTP: awing60"}

            # 2b. Meraki Click-Through Grant URL
            if base_grant and ("network-auth.com" in base_grant or "splash" in base_grant):
                grant_params = {"continue_url": qs.get("user_continue_url", ["http://v1.awingconnect.vn/Success"])[0], "duration": "7200"}
                r = session.get(base_grant, params=grant_params, headers=headers, timeout=3.5)
                self._follow_html_redirects(session, r, headers=headers)
                return {"success": True, "message": "Gửi xác thực Cisco Meraki Grant HTTP"}

            # 2c. Form-based extraction
            if soup:
                m_form = soup.find("form", {"name": "ciscoMeraki"}) or soup.find("form", id="frmLogin")
                if m_form:
                    m_action = m_form.get("action") or base_grant or direct_login or ""
                    m_name = (m_form.get("name") or "").lower()
                    if m_name == "ciscomeraki" or "network-auth.com" in m_action or "splash" in m_action:
                        if m_action.startswith("http"):
                            has_user = bool((m_form.find("input", {"name": "username"}) or {}).get("value"))
                            defaults = None if has_user else {"continue_url": "http://v1.awingconnect.vn/Success", "duration": "7200"}
                            res_sub = _submit_form(m_form, m_action, defaults=defaults, extra_headers=headers)
                            if res_sub:
                                r, sub_data = res_sub
                                self._follow_html_redirects(session, r, headers=headers)
                                msg = f"Gửi xác thực Cisco Meraki HTTP: {sub_data.get('username')}" if sub_data.get("username") else "Gửi xác thực Cisco Meraki Grant HTTP"
                                return {"success": True, "message": msg}
        except Exception:
            pass

        # 3. MikroTik
        try:
            if soup:
                form = soup.find("form", {"name": "mikrotik"}) or soup.find("form", id="frmLogin")
                if form:
                    fallback_act = qs.get("login_url", [None])[0] or (f"{parsed_url.scheme}://{parsed_url.netloc}/login" if "186.186." in portal_url else "")
                    action = form.get("action") or fallback_act
                    form_name = (form.get("name") or "").lower()
                    data = {inp.get("name"): inp.get("value", "") for inp in form.find_all("input") if inp.get("name")}
                    is_mikrotik = (
                        form_name == "mikrotik"
                        or "186.186." in action
                        or "186.186." in portal_url
                        or (action.rstrip("/").endswith("/login") and data.get("username"))
                        or (data.get("username", "").lower().startswith("awing") and ("dst" in data or "popup" in data))
                    )
                    if is_mikrotik and data.get("username") and action:
                        _, sub_data = _submit_form(form, fallback_act)
                        return {"success": True, "message": f"Gửi xác thực MikroTik HTTP: {sub_data.get('username')}"}
        except Exception:
            pass

        # 4. ChilliSpot / CoovaChilli UAM (e.g. :3990/logon or uamip/uamport)
        try:
            if soup:
                form = soup.find("form", id="frmLogin") or soup.find("form", {"name": "frmLogin"})
                if form:
                    action = form.get("action") or ""
                    uamip_in = form.find("input", {"name": "uamip"})
                    if ":3990" in action or "/logon" in action or uamip_in or "uam" in action.lower():
                        data = {inp.get("name"): inp.get("value", "") for inp in form.find_all("input") if inp.get("name")}
                        if data.get("username") or data.get("response"):
                            _, sub_data = _submit_form(form)
                            return {"success": True, "message": f"Gửi xác thực ChilliSpot/UAM HTTP: {sub_data.get('username', 'awing')}"}
        except Exception:
            pass

        if config.get("debug_mode", False):
            dbg_id = getattr(session, "_debug_dir", None) or make_debug_session_id("awing")
            save_debug_artifact(dbg_id, "05_failed_portal.html", html or "")
            save_debug_artifact(dbg_id, "05_failed_meta.txt", f"portal_url={portal_url}\nspa_err={spa_err}\nwimesh_err={wimesh_err}\nredir_err={redir_err}\n")
            if soup and parsed_url.netloc:
                for idx, sc in enumerate(soup.find_all("script", src=True)):
                    src = urllib.parse.urljoin(portal_url, sc["src"])
                    try:
                        r_js = session.get(src, timeout=2.5)
                        r_js.encoding = "utf-8"
                        save_debug_artifact(dbg_id, f"06_script_{idx}.js", f"// {src}\n{r_js.text}")
                    except Exception:
                        pass

        title = soup.title.string.strip() if (soup and soup.title and soup.title.string) else ""
        reason = spa_err or wimesh_err or redir_err or f"HTTP không tìm thấy form tại {portal_url} ({title or 'no title'})"
        return {"success": False, "message": reason}

    def get_browser_script(self) -> str:
        """Universal browser automation script for AWING portals."""
        return """
        (function() {
            let result = { status: "searching", buttonClicked: null };

            try {
                // 0. Bypass Chrome/Edge SSL / Insecure connection warning interstitial
                let sslProceed = document.getElementById("proceed-button")
                    || document.getElementById("proceed-link")
                    || document.getElementById("details-button")
                    || document.getElementById("primary-button")
                    || Array.from(document.querySelectorAll("button, a, div[role='button'], input[type='button']")).find(el => {
                        let t = (el.innerText || el.textContent || el.value || "").trim().toLowerCase();
                        return t.includes("tiếp tục đến trang web") || t.includes("tiếp tục truy cập") || t.includes("continue to site") || (t.includes("proceed") && !t.includes("login"));
                    });
                if (sslProceed) {
                    try {
                        try { sslProceed.dispatchEvent(new MouseEvent('mouseover', { bubbles: true })); } catch(e) {}
                        try { sslProceed.dispatchEvent(new MouseEvent('mousedown', { bubbles: true })); } catch(e) {}
                        try { sslProceed.dispatchEvent(new MouseEvent('mouseup', { bubbles: true })); } catch(e) {}
                        sslProceed.click();
                        result.status = "clicked";
                        result.buttonClicked = (sslProceed.innerText || sslProceed.textContent || sslProceed.value || "Bỏ qua cảnh báo bảo mật").trim();
                        return result;
                    } catch(e) {}
                }

                function isVisible(el) {
                    if (!el) return false;
                    try {
                        if (typeof el.checkVisibility === 'function') {
                            return el.checkVisibility({ checkOpacity: true, checkVisibilityCSS: true });
                        }
                        let s = window.getComputedStyle(el);
                        if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
                        return el.offsetParent !== null || (el.getClientRects && el.getClientRects().length > 0);
                    } catch(e) { return true; }
                }

                function simulateClick(el) {
                    if (!el) return false;
                    try { el.scrollIntoView({ behavior: 'instant', block: 'center' }); } catch(e) {}
                    try {
                        if (typeof MouseEvent !== 'undefined') {
                            el.dispatchEvent(new MouseEvent('mouseover', { bubbles: true, cancelable: true }));
                            el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
                            el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
                        }
                    } catch(e) {}
                    try { el.click(); } catch(e) {}
                    return true;
                }

                function isTrueMikrotikForm(f) {
                    if (!f) return false;
                    let name = (f.getAttribute("name") || "").toLowerCase();
                    let action = (f.getAttribute("action") || "").toLowerCase();
                    let href = window.location.href.toLowerCase();
                    if (name === "ciscomeraki" || name === "extreme" || action.includes("hslogin.cgi") || action.includes("network-auth.com") || action.includes(":3990") || action.includes("/logon")) {
                        return false;
                    }
                    return name === "mikrotik" || action.includes("186.186.") || href.includes("186.186.");
                }

                // 1. Dismiss survey popup
                let remindBtn = document.getElementById("remind-me")
                    || document.querySelector(".popup-form__remind-me-btn")
                    || Array.from(document.querySelectorAll("#awing-captive__customer-popup button, #awing-captive__customerscreen button, button, a")).find(b => {
                        let t = (b.innerText || b.textContent || "").trim().toLowerCase();
                        return (t.includes("nhắc tôi sau") || t.includes("remind me") || t.includes("nhắc lại sau") || t.includes("để sau")) && isVisible(b);
                    });

                if (remindBtn && isVisible(remindBtn)) {
                    try {
                        simulateClick(remindBtn);
                        if (typeof helper !== "undefined" && typeof helper.remindLater === "function") {
                            try { helper.remindLater(); } catch(e) {}
                        }
                        if (window.awingStateMachineContextActions && typeof window.awingStateMachineContextActions.customerFilterFormRemindLater === "function") {
                            try { window.awingStateMachineContextActions.customerFilterFormRemindLater(); } catch(e) {}
                        }
                        result.status = "advanced_state";
                        result.buttonClicked = "Bỏ qua khảo sát";
                        return result;
                    } catch(e) {}
                }

                let customerPopup = document.getElementById("awing-captive__customer-popup") || document.getElementById("awing-captive__customerscreen");
                if (customerPopup && isVisible(customerPopup)) {
                    let handled = false;
                    if (typeof helper !== "undefined" && typeof helper.remindLater === "function") {
                        try { helper.remindLater(); handled = true; } catch(e) {}
                    }
                    if (window.awingStateMachineContextActions && typeof window.awingStateMachineContextActions.customerFilterFormRemindLater === "function") {
                        try { window.awingStateMachineContextActions.customerFilterFormRemindLater(); handled = true; } catch(e) {}
                    }
                    if (handled) {
                        result.status = "advanced_state";
                        result.buttonClicked = "Bỏ qua khảo sát";
                        return result;
                    }
                }

                // 2. Dismiss voucher overlay
                let cpaSecondary = Array.from(document.querySelectorAll("button.option-secondary, .option-button, button, a")).find(b => {
                    let t = (b.innerText || b.textContent || "").toLowerCase();
                    return (t.includes("chỉ kết nối") || t.includes("bỏ qua") || b.classList.contains("option-secondary")) && isVisible(b);
                });
                if (cpaSecondary) {
                    try {
                        simulateClick(cpaSecondary);
                        result.status = "advanced_state";
                        result.buttonClicked = "Bỏ qua voucher";
                        return result;
                    } catch(e) {}
                }

                // 3. Click connect button
                let connectKeywords = [
                    "kết nối internet", "tiếp tục để kết nối", "internet access",
                    "kết nối ngay", "truy cập ngay", "chỉ kết nối", "kết nối", "connect"
                ];
                let acceptBtn = document.getElementById("acceptconnection_BannerOverflow")
                    || document.getElementById("logo_button")
                    || document.querySelector("button.connect-button, .btn-connect, [class*='connect']")
                    || Array.from(document.querySelectorAll("button, a, div[role='button'], input[type='button'], input[type='submit']")).find(b => {
                        let t = (b.innerText || b.textContent || b.value || "").trim().toLowerCase();
                        return connectKeywords.some(kw => t.includes(kw)) && isVisible(b);
                    });

                if (acceptBtn && isVisible(acceptBtn)) {
                    let isDisabled = acceptBtn.disabled || acceptBtn.getAttribute("aria-disabled") === "true" || acceptBtn.classList.contains("disabled");
                    if (isDisabled) {
                        result.status = "waiting_ad_timer";
                        result.buttonClicked = "Đang đếm ngược";
                        return result;
                    }
                    if (acceptBtn.dataset && acceptBtn.dataset.autowificlicked === "true") {
                        result.status = "waiting_ad_timer";
                        result.buttonClicked = "Đang kết nối...";
                        return result;
                    }
                    try {
                        acceptBtn.dataset.autowificlicked = "true";
                        simulateClick(acceptBtn);
                        if (window.awingStateMachineContextActions && typeof window.awingStateMachineContextActions.nextView === "function") {
                            try { window.awingStateMachineContextActions.nextView(); } catch(e) {}
                        }
                        result.status = "clicked";
                        result.buttonClicked = "Kết nối Internet";
                        return result;
                    } catch(e) {}
                }

                // 4. Click banner image
                let bannerImg = document.getElementById("banner");
                if (bannerImg && bannerImg.getAttribute("onclick") && isVisible(bannerImg)) {
                    if (bannerImg.dataset && bannerImg.dataset.autowificlicked === "true") {
                        result.status = "waiting_ad_timer";
                        result.buttonClicked = "Đang kết nối...";
                        return result;
                    }
                    try {
                        bannerImg.dataset.autowificlicked = "true";
                        simulateClick(bannerImg);
                        if (window.awingStateMachineContextActions && typeof window.awingStateMachineContextActions.nextView === "function") {
                            try { window.awingStateMachineContextActions.nextView(); } catch(e) {}
                        }
                        result.status = "clicked";
                        result.buttonClicked = "Kết nối Internet";
                        return result;
                    } catch(e) {}
                }

                // 5. Advance state machine
                let stateAdvanced = false;
                if (window.awingStateMachineContextActions) {
                    let actions = window.awingStateMachineContextActions;
                    if (typeof actions.nextView === "function") {
                        try { actions.nextView(); stateAdvanced = true; } catch(e) {}
                    }
                    if (typeof actions.completeAd === "function") {
                        try { actions.completeAd(); stateAdvanced = true; } catch(e) {}
                    }
                }

                // 6. Authenticating screen
                let welcome = document.getElementById("awing-captive__welcome-loading");
                let isWelcomeVisible = welcome && isVisible(welcome);

                if (isWelcomeVisible || stateAdvanced) {
                    let frmLogin = document.getElementById("frmLogin");
                    let frmName = frmLogin ? (frmLogin.getAttribute("name") || "").toLowerCase() : "";

                    // MikroTik bypass
                    let mBehind = document.querySelector("form[name='mikrotik']")
                        || (isTrueMikrotikForm(frmLogin) ? frmLogin : null);

                    if (mBehind && isTrueMikrotikForm(mBehind)) {
                        let uB = mBehind.querySelector("input[name='username']");
                        if (uB && uB.value) {
                            try {
                                if (!mBehind.action || mBehind.action === window.location.href) {
                                    mBehind.action = "http://186.186.0.1/login";
                                }
                                mBehind.submit();
                                result.status = "clicked";
                                result.buttonClicked = "Bypass MikroTik";
                                return result;
                            } catch(e) {}
                        }
                    }

                    if (frmLogin && (!frmLogin.action || !frmLogin.action.startsWith("http"))) {
                        try {
                            let u = new URL(window.location.href);
                            let bg = u.searchParams.get("base_grant_url") || u.searchParams.get("login_url");
                            if (bg) frmLogin.action = bg;
                        } catch(e) {}
                    }

                    let authenType = (window.awingStateMachineContext && typeof window.awingStateMachineContext.getAuthenType === "function")
                        ? window.awingStateMachineContext.getAuthenType() : 0;
                    let counterEl = document.getElementById("awing-captive__welcome-counter");
                    let counterVal = counterEl ? parseInt(counterEl.innerText || counterEl.textContent || "0") : 0;
                    let frmAction = frmLogin ? (frmLogin.action || "").toLowerCase() : "";

                    // Case A: Top-level form grant submit
                    let isFormGrant = authenType === 1 || frmAction.includes("/splash/grant") || frmAction.includes(":3990") || frmAction.includes("/logon");
                    if (isFormGrant && frmLogin && frmLogin.action && frmLogin.action.startsWith("http")) {
                        if (!frmLogin.dataset || frmLogin.dataset.autowififormsubmitted !== "true") {
                            if (frmLogin.dataset) frmLogin.dataset.autowififormsubmitted = "true";
                            frmLogin.removeAttribute("target");
                            try {
                                if (window.awingUIActions && typeof window.awingUIActions.SubmitAuthenticationForm === "function") {
                                    window.awingUIActions.SubmitAuthenticationForm();
                                } else {
                                    frmLogin.submit();
                                }
                            } catch(e) {
                                frmLogin.submit();
                            }
                            result.status = "clicked";
                            result.buttonClicked = (frmAction.includes(":3990") || frmAction.includes("/logon")) ? "Xác thực biểu mẫu UAM" : "Xác thực Cisco Meraki Grant";
                            return result;
                        }
                    }

                    // Case B: Iframe authentication
                    let isIframeAuthen = (authenType === 2 || frmName === "extreme" || (frmLogin && frmLogin.getAttribute("target") === "loginFrame"))
                        && !isFormGrant;

                    if (isIframeAuthen && !document.querySelector("#redirecting-iframe") && window.awingUIActions && typeof window.awingUIActions.SubmitAuthenticationFormWithIframe === "function") {
                        try {
                            window.awingUIActions.SubmitAuthenticationFormWithIframe();
                            result.status = "clicked";
                            result.buttonClicked = frmName === "ciscomeraki" ? "Xác thực Cisco Meraki" : "Xác thực Extreme Networks";
                            return result;
                        } catch(e) {}
                    }

                    // Case C: Rescue stuck at 90-99%
                    if (counterVal >= 90 && frmLogin && frmLogin.action && frmLogin.action.startsWith("http")) {
                        if (!frmLogin.dataset || frmLogin.dataset.autowifirescued !== "true") {
                            if (frmLogin.dataset) frmLogin.dataset.autowifirescued = "true";
                            frmLogin.removeAttribute("target");
                            frmLogin.submit();
                            result.status = "clicked";
                            result.buttonClicked = "Giải cứu 99% (Top-level submit)";
                            return result;
                        }
                    }

                    if (isWelcomeVisible) {
                        result.status = "waiting_ad_timer";
                        result.buttonClicked = "Đang kết nối...";
                        return result;
                    }
                }

                if (stateAdvanced) {
                    result.status = "advanced_state";
                    result.buttonClicked = "Bỏ qua quảng cáo";
                    return result;
                }

            } catch (err) {
                result.status = "error: " + err.message;
            }

            return result;
        })();
        """
