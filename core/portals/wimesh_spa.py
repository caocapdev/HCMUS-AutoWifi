import base64
import hashlib
import json
import random
import re
import time
import urllib.parse
from typing import Optional, Tuple

import requests
from bs4 import BeautifulSoup

from core.config import config, save_debug_artifact, make_debug_session_id

# Standard AES Rijndael S-box & Inverse S-box
_SBOX = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)

_PEM_CACHE = {}


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if (a & 0x80) else (a << 1) & 0xFF


def _gmul(a: int, b: int) -> int:
    res = 0
    for _ in range(8):
        if b & 1:
            res ^= a
        a = _xtime(a)
        b >>= 1
    return res


def _aes_expand_key(key: bytes) -> list:
    nk = len(key) // 4
    nr = nk + 6
    w = [list(key[4 * i:4 * i + 4]) for i in range(nk)]
    for i in range(nk, 4 * (nr + 1)):
        temp = list(w[i - 1])
        if i % nk == 0:
            temp = [_SBOX[temp[1]] ^ _RCON[i // nk], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        w.append([w[i - nk][j] ^ temp[j] for j in range(4)])
    return [sum(w[4 * r:4 * (r + 1)], []) for r in range(nr + 1)]


def _aes_decrypt_block(block: bytes, round_keys: list) -> bytes:
    nr = len(round_keys) - 1
    s = list(block)
    for i in range(16):
        s[i] ^= round_keys[nr][i]

    for rnd in range(nr - 1, -1, -1):
        # InvShiftRows + InvSubBytes
        s = [
            _INV_SBOX[s[0]], _INV_SBOX[s[13]], _INV_SBOX[s[10]], _INV_SBOX[s[7]],
            _INV_SBOX[s[4]], _INV_SBOX[s[1]], _INV_SBOX[s[14]], _INV_SBOX[s[11]],
            _INV_SBOX[s[8]], _INV_SBOX[s[5]], _INV_SBOX[s[2]], _INV_SBOX[s[15]],
            _INV_SBOX[s[12]], _INV_SBOX[s[9]], _INV_SBOX[s[6]], _INV_SBOX[s[3]],
        ]
        rk = round_keys[rnd]
        for i in range(16):
            s[i] ^= rk[i]
        if rnd > 0:
            for c in range(0, 16, 4):
                a0, a1, a2, a3 = s[c], s[c + 1], s[c + 2], s[c + 3]
                s[c] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                s[c + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                s[c + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                s[c + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
    return bytes(s)


def aes_cbc_decrypt(ct: bytes, key: bytes, iv: bytes) -> bytes:
    rks = _aes_expand_key(key)
    out = bytearray()
    prev = iv
    for i in range(0, len(ct), 16):
        blk = ct[i:i + 16]
        dec = _aes_decrypt_block(blk, rks)
        out.extend(dec[j] ^ prev[j] for j in range(16))
        prev = blk
    pad = out[-1]
    if 1 <= pad <= 16 and out[-pad:] == bytes([pad]) * pad:
        return bytes(out[:-pad])
    return bytes(out)


def _der_read(data: bytes, idx: int) -> Tuple[int, bytes, int]:
    tag = data[idx]
    idx += 1
    length = data[idx]
    idx += 1
    if length & 0x80:
        n_bytes = length & 0x7F
        length = int.from_bytes(data[idx:idx + n_bytes], "big")
        idx += n_bytes
    return tag, data[idx:idx + length], idx + length


def _parse_pkcs8_rsa(pem: str) -> Tuple[int, int]:
    b64 = re.sub(r"-----[A-Z ]+-----|\s+", "", pem.replace("\\n", "\n"))
    der = base64.b64decode(b64)
    _, seq_body, _ = _der_read(der, 0)
    pos = 0
    _, _, pos = _der_read(seq_body, pos)  # version
    _, _, pos = _der_read(seq_body, pos)  # algorithm identifier
    _, rsa_oct, _ = _der_read(seq_body, pos)
    _, rsa_body, _ = _der_read(rsa_oct, 0)
    rpos = 0
    _, _, rpos = _der_read(rsa_body, rpos)  # version
    _, n_bytes, rpos = _der_read(rsa_body, rpos)
    _, _, rpos = _der_read(rsa_body, rpos)  # e
    _, d_bytes, _ = _der_read(rsa_body, rpos)
    return int.from_bytes(n_bytes, "big"), int.from_bytes(d_bytes, "big")


def _mgf1_sha1(seed: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        out.extend(hashlib.sha1(seed + counter.to_bytes(4, "big")).digest())
        counter += 1
    return bytes(out[:length])


def rsa_oaep_decrypt(ct: bytes, pem: str) -> bytes:
    n, d = _parse_pkcs8_rsa(pem)
    k = (n.bit_length() + 7) // 8
    em = pow(int.from_bytes(ct, "big"), d, n).to_bytes(k, "big")
    hlen = 20
    if em[0] != 0:
        raise ValueError("Invalid OAEP padding byte")
    masked_seed = em[1:1 + hlen]
    masked_db = em[1 + hlen:]
    seed_mask = _mgf1_sha1(masked_db, hlen)
    seed = bytes(a ^ b for a, b in zip(masked_seed, seed_mask))
    db_mask = _mgf1_sha1(seed, k - hlen - 1)
    db = bytes(a ^ b for a, b in zip(masked_db, db_mask))
    if db[:hlen] != hashlib.sha1(b"").digest():
        raise ValueError("OAEP label hash mismatch")
    sep_idx = db.index(b"\x01", hlen)
    return db[sep_idx + 1:]


def decrypt_wimesh_config(cfg_json: dict, pem: str) -> dict:
    aes_key = rsa_oaep_decrypt(base64.b64decode(cfg_json["encryptedAesKey"]), pem)
    iv = base64.b64decode(cfg_json["iv"])
    ct = base64.b64decode(cfg_json["encryptedConfig"])
    return json.loads(aes_cbc_decrypt(ct, aes_key, iv).decode("utf-8"))


def _parse_wifi_info_json(html: str) -> Optional[dict]:
    m = re.search(r"const\s+wifiInfo\s*=\s*(\{.*?\})\s*;", html, re.S)
    if not m:
        return None
    raw = m.group(1)
    # Quote unquoted JS object keys while keeping strings like "http://..." intact
    fixed = re.sub(r'([{,])\s*([A-Za-z_][A-Za-z0-9_]*)\s*:', r'\1"\2":', raw)
    return json.loads(fixed)


def resolve_wimesh_spa_redirect(session: requests.Session, portal_url: str, html: str) -> Tuple[Optional[str], Optional[str], str]:
    """Resolves Wi-Mesh React gateway (`const wifiInfo=...`) via `/assets/config.json` and `/api-connect/check/`."""
    if not html or "wifiInfo" not in html:
        return None, None, ""
    try:
        wifi_info = _parse_wifi_info_json(html)
        if not wifi_info:
            return None, None, ""

        for field in ("chap_challenge", "chap_id"):
            if wifi_info.get(field):
                wifi_info[field] = ",".join(f"{ord(c):03o}" for c in str(wifi_info[field]))

        parsed = urllib.parse.urlparse(portal_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"

        pem = None
        soup = BeautifulSoup(html, "html.parser")
        for sc in soup.find_all("script", src=True):
            src_url = urllib.parse.urljoin(portal_url, sc["src"])
            if src_url in _PEM_CACHE:
                pem = _PEM_CACHE[src_url]
                break
            try:
                js_txt = session.get(src_url, timeout=3.0).text
                m_pem = re.search(r"-----BEGIN PRIVATE KEY-----.*?-----END PRIVATE KEY-----", js_txt, re.S)
                if m_pem:
                    pem = m_pem.group(0)
                    _PEM_CACHE[src_url] = pem
                    break
            except Exception:
                pass
        if not pem:
            return None, None, "Không tìm thấy PEM key trong bundle Wi-Mesh"

        r_cfg = session.get(f"{origin}/assets/config.json", timeout=3.0)
        if not r_cfg.ok:
            return None, None, f"Wi-Mesh /assets/config.json HTTP {r_cfg.status_code}"
        cfg = decrypt_wimesh_config(r_cfg.json(), pem)

        build_info = {}
        try:
            r_bi = session.get(f"{origin}/build-info.json", timeout=1.5)
            if r_bi.ok:
                build_info = r_bi.json()
        except Exception:
            pass

        qs = urllib.parse.parse_qs(parsed.query)
        campaign_code = qs.get("code", [None])[0]
        route = wifi_info.get("route") if parsed.path == "/connect" else (parsed.path or "/login")
        payload_wifi = {**wifi_info, "route": route, **build_info}
        device_id = hashlib.md5(f"{time.time()}{random.randint(0, 999999)}".encode()).hexdigest().upper()
        payload = {
            "device": {
                "deviceId": device_id, "userId": 0, "deviceName": "MyDevice",
                "os": "", "osVersion": "", "appVersion": "",
                "network": "WiFi", "type": "", "status": "",
                "createdAt": None, "updatedAt": None, "deletedAt": None, "expiredAt": None,
            },
            "wifiInfo": payload_wifi,
            "campaignCode": campaign_code,
        }

        dbg_id = getattr(session, "_debug_dir", None) or make_debug_session_id("wimesh")
        if config.get("debug_mode", False):
            save_debug_artifact(dbg_id, "02_wimesh_config.json", json.dumps(cfg, indent=2, ensure_ascii=False))

        servers = cfg.get("listServer") or []
        retries = max(1, int(cfg.get("retryTimes") or 1))
        last_err = ""
        for srv in servers:
            api_url = srv if str(srv).startswith("http") else f"http://{srv}"
            check_url = f"{api_url.rstrip('/')}/api-connect/check/"
            for _ in range(retries):
                try:
                    rc = session.post(check_url, json=payload, timeout=4.0)
                    res_json = rc.json()
                    if config.get("debug_mode", False):
                        save_debug_artifact(dbg_id, "03_wimesh_check.json", json.dumps(res_json, indent=2, ensure_ascii=False))
                    if res_json.get("result"):
                        data = res_json.get("data") or {}
                        action_type = str(data.get("run") or data.get("type") or "").upper()
                        if action_type == "REDIRECT" and data.get("url"):
                            r_dest = session.get(data["url"], timeout=3.5, allow_redirects=True)
                            if not r_dest.encoding or r_dest.encoding.lower() == "iso-8859-1":
                                r_dest.encoding = "utf-8"
                            return r_dest.url, r_dest.text, ""
                        return None, None, f"Wi-Mesh check trả về type={action_type or None}"
                    last_err = f"Wi-Mesh check result=false: {res_json}"
                except Exception as exc:
                    last_err = f"Wi-Mesh check {check_url} lỗi: {exc}"
        return None, None, last_err or "Wi-Mesh không có listServer"
    except Exception as exc:
        return None, None, f"Lỗi giải mã Wi-Mesh SPA: {exc}"
