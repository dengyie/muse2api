"""账号登录凭据加密、TOTP 计算与 One-Mail OTP 拉取（纯标准库 + requests）。"""
from __future__ import annotations

import base64
import hashlib
import hmac
import html as _html
import ipaddress
import re
import secrets
import struct
import time
from urllib.parse import quote, urlsplit


_ENC_PREFIX = "v1:"


def _derive_keys(master_key: str) -> tuple[bytes, bytes]:
    raw = (master_key or "").encode("utf-8")
    if not raw:
        raise ValueError("MUSE2API_CREDENTIAL_KEY 未配置")
    enc_key = hmac.new(raw, b"muse2api-cred-enc-v1", hashlib.sha256).digest()
    mac_key = hmac.new(raw, b"muse2api-cred-mac-v1", hashlib.sha256).digest()
    return enc_key, mac_key


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(
            enc_key, nonce + struct.pack(">Q", counter), hashlib.sha256
        ).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def seal_secret(plaintext: str, master_key: str) -> str:
    """使用 SHA256-CTR + HMAC-SHA256 (Encrypt-then-MAC) 加密敏感凭据。"""
    if not plaintext:
        return ""
    enc_key, mac_key = _derive_keys(master_key)
    nonce = secrets.token_bytes(16)
    pt = plaintext.encode("utf-8")
    ks = _keystream(enc_key, nonce, len(pt))
    ct = bytes(a ^ b for a, b in zip(pt, ks))
    mac = hmac.new(mac_key, b"v1" + nonce + ct, hashlib.sha256).digest()
    return (
        _ENC_PREFIX
        + base64.urlsafe_b64encode(nonce).decode("ascii")
        + ":"
        + base64.urlsafe_b64encode(ct).decode("ascii")
        + ":"
        + base64.urlsafe_b64encode(mac).decode("ascii")
    )


def unseal_secret(token: str, master_key: str) -> str:
    """解密 seal_secret 产出的密文；校验 MAC 失败抛出 ValueError。"""
    if not token:
        return ""
    if not token.startswith(_ENC_PREFIX):
        raise ValueError("未知的凭据密文格式")
    parts = token[len(_ENC_PREFIX):].split(":")
    if len(parts) != 3:
        raise ValueError("凭据密文结构损坏")
    enc_key, mac_key = _derive_keys(master_key)
    nonce = base64.urlsafe_b64decode(parts[0].encode("ascii"))
    ct = base64.urlsafe_b64decode(parts[1].encode("ascii"))
    mac = base64.urlsafe_b64decode(parts[2].encode("ascii"))
    expected = hmac.new(mac_key, b"v1" + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        raise ValueError("凭据密文校验失败（密钥不匹配或数据被篡改）")
    ks = _keystream(enc_key, nonce, len(ct))
    pt = bytes(a ^ b for a, b in zip(ct, ks))
    return pt.decode("utf-8")


def generate_totp(secret: str, ts: float | None = None, digits: int = 6,
                  period: int = 30) -> str:
    """RFC 6238 TOTP 生成（纯标准库，不依赖 pyotp）。"""
    cleaned = re.sub(r"[\s\-]+", "", (secret or "").strip()).upper()
    if not cleaned:
        raise ValueError("TOTP 密钥为空")
    pad = (-len(cleaned)) % 8
    if pad:
        cleaned += "=" * pad
    key = base64.b32decode(cleaned, casefold=True)
    counter = int((time.time() if ts is None else ts) // period)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10 ** digits)).zfill(digits)


def mask_identifier(identifier: str) -> str:
    """邮箱/用户名脱敏展示（如 m***@example.com）。"""
    s = (identifier or "").strip()
    if not s:
        return ""
    if "@" in s:
        local, domain = s.split("@", 1)
        if len(local) <= 2:
            masked_local = local[0] + "***"
        else:
            masked_local = local[0] + "***" + local[-1]
        return f"{masked_local}@{domain}"
    if len(s) <= 3:
        return s[0] + "***"
    return s[:2] + "***" + s[-1]


def validate_code_api_url(url: str) -> str:
    """Validate external OTP code-api URL (HTTPS public host only, no SSRF targets)."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise ValueError("取码 API URL 格式非法") from exc
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("取码 API URL 仅允许 https:// 公网地址")
    host = parts.hostname.lower().strip("[]")
    if host in ("localhost",) or host.endswith((".local", ".internal")):
        raise ValueError("取码 API URL 禁止指向本地或内网主机")
    try:
        ip = ipaddress.ip_address(host)
        if not ip.is_global:
            raise ValueError("取码 API URL 禁止指向私有或保留 IP")
    except ValueError as exc:
        if "禁止" in str(exc):
            raise
    return raw


def parse_code_link_url(url: str) -> tuple[str, str]:
    """Parse external OTP viewer URL into (code_api_url, token).

    Supported viewer URLs:
    - '<origin>/code#<token>'      -> ('<origin>/code-api/latest', token)  [Bearer header]
    - '<origin>/mail/<token>'      -> ('<origin>/api/mail/', token)         [path token]
    """
    raw = (url or "").strip()
    parts = urlsplit(raw)
    if parts.scheme.lower() != "https" or not parts.hostname:
        raise ValueError("取码链接仅支持 https://")
    path = (parts.path or "").rstrip("/")
    netloc = parts.netloc
    if path.endswith("/code"):
        token = (parts.fragment or "").strip()
        if not token or not re.fullmatch(r"[A-Za-z0-9_-]{20,256}", token):
            raise ValueError("取码链接缺少有效 #token")
        prefix = path[:-len("/code")]
        api_url = validate_code_api_url(f"https://{netloc}{prefix}/code-api/latest")
        return api_url, token
    m_mail = re.match(r"^(.*)/mail/([A-Za-z0-9_-]{16,256})$", path)
    if m_mail:
        prefix, token = m_mail.group(1), m_mail.group(2)
        api_url = validate_code_api_url(f"https://{netloc}{prefix}/api/mail/")
        return api_url, token
    raise ValueError("暂仅支持 /code#<token> 或 /mail/<token> 链接格式")


def public_auth_profile(profile: dict | None) -> dict | None:
    """账号对外可见的自动登录摘要（绝不含任何密文或明文凭据）。"""
    if not profile:
        return None
    auth_type = profile.get("auth_type") or "password"
    has_jwt = bool(profile.get("onemail_jwt_enc"))
    has_code_api = bool(profile.get("code_api_token_enc") and profile.get("code_api_url"))
    uses_global_onemail = bool(profile.get("use_global_onemail")) or (
        auth_type == "email_otp" and not has_jwt and not has_code_api
    )
    if has_code_api:
        onemail_mode = "code_api"
    elif has_jwt:
        onemail_mode = "jwt"
    elif uses_global_onemail:
        onemail_mode = "unified"
    else:
        onemail_mode = ""
    code_api_host = ""
    if profile.get("code_api_url"):
        try:
            code_api_host = (urlsplit(str(profile["code_api_url"])).hostname or "").lower()
        except ValueError:
            code_api_host = ""
    return {
        "configured": True,
        "auth_type": auth_type,
        "identifier_masked": mask_identifier(profile.get("identifier") or ""),
        "has_password": bool(profile.get("password_enc")),
        "has_totp": bool(profile.get("totp_secret_enc")),
        "has_onemail": has_jwt,
        "has_code_api": has_code_api,
        "code_api_host": code_api_host,
        "uses_global_onemail": uses_global_onemail,
        "onemail_mode": onemail_mode,
        "onemail_base": profile.get("onemail_base") or "",
        "auto_relogin": bool(profile.get("auto_relogin", True)),
        "last_relogin_at": profile.get("last_relogin_at"),
        "last_relogin_ok": profile.get("last_relogin_ok"),
        "last_relogin_error": profile.get("last_relogin_error") or "",
        "needs_manual": bool(profile.get("needs_manual", False)),
    }


def _parse_mail_ts(raw: str | int | float | None) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        return val / 1000.0 if val > 1e11 else val
    s = str(raw).strip()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        val = float(s)
        if val <= 0:
            return None
        return val / 1000.0 if val > 1e11 else val
    if len(s) < 19:
        return None
    normalized = s[:19].replace("T", " ")
    try:
        import calendar
        tm = time.strptime(normalized, "%Y-%m-%d %H:%M:%S")
        return float(calendar.timegm(tm))
    except ValueError:
        return None


def _is_muse_sender(src: str) -> bool:
    low = (src or "").lower()
    return (not low) or any(k in low for k in ("muse", "meta", "hatch", "noreply", "no-reply"))


def _matches_recipient(mail: dict, target_addr: str) -> bool:
    target = (target_addr or "").strip().lower()
    if not target:
        return True
    candidates: list[str] = []
    for k in ("to_addr", "to", "alias", "alias_addr", "delivered_to"):
        v = mail.get(k)
        if isinstance(v, str) and v.strip():
            candidates.append(v.strip().lower())
    recips = mail.get("recipients")
    if isinstance(recips, list):
        for r in recips:
            if isinstance(r, str) and r.strip():
                candidates.append(r.strip().lower())
    if not candidates:
        return True
    return target in candidates


def _extract_muse_code_or_link(mail: dict) -> tuple[str | None, str | None]:
    """从单封 One-Mail 邮件中提取 Muse/Meta 验证码或 magic link。"""
    sender = f"{mail.get('source') or ''} {mail.get('sender') or ''} {mail.get('from_addr') or ''}".lower()
    subject = str(mail.get("subject") or "")
    body_text = str(mail.get("text") or mail.get("text_body") or "")
    body_html = str(mail.get("html") or mail.get("html_body") or "")
    body = f"{body_text}\n{body_html}"
    combined = f"{sender}\n{subject}\n{body}".lower()
    if not any(k in combined for k in ("muse", "meta", "hatch", "verification", "login", "code", "sign in")):
        return None, None
    # 1. Explicit keyword-adjacent numeric OTP (preferred over footer links like login_alerts)
    clean_text = re.sub(r"<[^>]+>", " ", f"{subject}\n{body_text}\n{body_html}")
    kw_otp = re.search(
        r"(?:code|otp|pin|verification|confirmation|验证码|代码)[^\d]{0,24}(\d{6,8})\b",
        clean_text,
        re.I,
    )
    if kw_otp:
        return kw_otp.group(1), None
    # 2. Magic link (strictly muse.ai / *.muse.ai / account.meta.com / auth.meta.com)
    body_unesc = _html.unescape(body)
    for m in re.finditer(
        r"https://(?:(?:[a-z0-9-]+\.)?muse\.ai|(?:account|auth)\.meta\.com)/[^\s\"'<>]+",
        body_unesc,
        re.I,
    ):
        cand = m.group(0).rstrip(".,);]")
        low_cand = cand.lower()
        if any(bad in low_cand for bad in ("unsubscribe", "privacy", "terms", "help", "support", "login_alert", "security/activity", "settings", "policy")):
            continue
        if any(k in low_cand for k in ("auth", "login", "verify", "token", "magic", "callback", "confirm")):
            return None, cand
    # 3. Fallback: standalone 6-8 digit OTP
    fb_otp = re.search(r"\b(\d{6,8})\b", clean_text)
    if fb_otp:
        return fb_otp.group(1), None
    return None, None


def fetch_code_api_otp(
    code_api_url: str,
    token: str,
    since_ts: float = 0.0,
    timeout: float = 45.0,
    poll_interval: float = 3.0,
    *,
    email_addr: str = "",
) -> tuple[str | None, str | None]:
    """轮询外部取码 API 获取本次登录触发的新验证码。

    支持两种接口格式（均强制 HTTPS 公网、禁重定向、防旧码、校验收件邮箱一致性）：
    - Bearer 模式（如 `.../code-api/latest`）：返回 `{address, latest: {code, source, received_at}}`
    - 路径令牌模式（`.../api/mail/`）：请求 `<url>/<token>`，返回 `{ok, email, messages: [{from, subject, received_at, text, otp_code}]}`
    """
    import requests
    safe_url = validate_code_api_url(code_api_url)
    tok = (token or "").strip()
    if not safe_url or not tok:
        raise ValueError("缺少外部取码 API 地址或令牌")

    path_mode = urlsplit(safe_url).path.rstrip("/").endswith("/api/mail")
    req_url = f"{safe_url.rstrip('/')}/{quote(tok, safe='')}" if path_mode else safe_url
    headers = {"Cache-Control": "no-store"}
    if not path_mode:
        headers["Authorization"] = f"Bearer {tok}"

    target_addr = (email_addr or "").strip().lower()
    deadline = time.monotonic() + max(5.0, timeout)
    cutoff = since_ts - 15.0

    while time.monotonic() < deadline:
        backoff_s = poll_interval
        try:
            r = requests.get(req_url, headers=headers, timeout=12, allow_redirects=False)
            if r.status_code in (401, 403, 404):
                raise ValueError(f"外部取码链接无效或已失效 (HTTP {r.status_code})")
            if r.status_code in (429, 503):
                backoff_s = max(backoff_s, 10.0)
            elif r.status_code == 200:
                data = r.json() or {}
                if path_mode:
                    if data.get("ok") is False:
                        time.sleep(min(backoff_s, max(0.2, deadline - time.monotonic())))
                        continue
                    addr = str(data.get("email") or "").strip().lower()
                    if target_addr and addr and addr != target_addr:
                        raise ValueError("外部取码链接绑定的邮箱与账号不一致")
                    for m in data.get("messages") or []:
                        if not isinstance(m, dict):
                            continue
                        src = str(m.get("from") or m.get("sender") or "")
                        rcv_ts = _parse_mail_ts(m.get("received_at"))
                        if rcv_ts is None:
                            continue
                        # Some mail viewers (e.g. musecdk.help) emit naive UTC+8 timestamps;
                        # normalize only when clearly ~8h ahead of wall clock so stale codes
                        # from minutes ago are still rejected accurately.
                        now_wall = time.time()
                        if 6 * 3600 <= (rcv_ts - now_wall) <= 9 * 3600:
                            rcv_ts -= 8 * 3600
                        if rcv_ts < cutoff:
                            continue
                        if not _is_muse_sender(src):
                            continue
                        code = str(m.get("otp_code") or "").strip()
                        if code and code.isdigit() and 4 <= len(code) <= 8:
                            return code, None
                        code2, link2 = _extract_muse_code_or_link({
                            "from_addr": src,
                            "subject": m.get("subject") or "",
                            "text_body": m.get("text") or "",
                        })
                        if code2 or link2:
                            return code2, link2
                else:
                    addr = str(data.get("address") or "").strip().lower()
                    if target_addr and addr and addr != target_addr:
                        raise ValueError("外部取码链接绑定的邮箱与账号不一致")
                    latest = data.get("latest") or {}
                    code = str(latest.get("code") or "").strip()
                    src = str(latest.get("source") or "")
                    rcv_ts = _parse_mail_ts(latest.get("received_at"))
                    if code and code.isdigit() and 4 <= len(code) <= 8 and _is_muse_sender(src):
                        if rcv_ts is not None and rcv_ts >= cutoff:
                            return code, None
        except ValueError:
            raise
        except Exception:
            pass
        time.sleep(min(backoff_s, max(0.2, deadline - time.monotonic())))
    return None, None


def fetch_onemail_otp(
    base_url: str,
    jwt: str = "",
    since_ts: float = 0.0,
    timeout: float = 45.0,
    poll_interval: float = 3.0,
    *,
    api_key: str = "",
    email_addr: str = "",
) -> tuple[str | None, str | None]:
    """轮询 One-Mail API 获取本次登录触发的新验证码或 magic link。

    支持两种通道：
    - 地址 JWT 模式（传入 jwt）：轮询 /api/verifcodes 与 /api/parsed_mails
    - 统一收件箱只读 Key 模式（传入 api_key + email_addr）：轮询
      /api/unified/verifcodes?addr=<email>&fresh=5 与 /api/unified/emails?to_addr=<email>

    返回 (otp_code, magic_link_url)。超时未收到返回 (None, None)。
    """
    import requests
    base = (base_url or "https://mail-api.mangoqwq.com").rstrip("/")
    use_jwt = bool((jwt or "").strip())
    use_unified = bool(not use_jwt and (api_key or "").strip() and (email_addr or "").strip())
    if not use_jwt and not use_unified:
        raise ValueError("缺少 One-Mail 凭据（需要 onemail_jwt 或全局 API Key + 邮箱地址）")

    token = jwt.strip() if use_jwt else api_key.strip()
    target_addr = (email_addr or "").strip().lower()
    headers = {"Authorization": f"Bearer {token}"}
    deadline = time.monotonic() + max(5.0, timeout)
    cutoff = since_ts - 15.0
    seen_ids: set[str] = set()

    while time.monotonic() < deadline:
        backoff_s = poll_interval
        # 1. 优先尝试 verifcodes（One-Mail 内置验证码提取，投影轻量）
        try:
            if use_unified:
                vc_url = f"{base}/api/unified/verifcodes?addr={quote(target_addr, safe='')}&fresh=5"
            else:
                vc_url = f"{base}/api/verifcodes?fresh=5&limit=10"
            r = requests.get(vc_url, headers=headers, timeout=8)
            if r.status_code in (401, 403):
                label = "JWT" if use_jwt else "API Key"
                raise ValueError(f"One-Mail {label} 无效或无权访问 (HTTP {r.status_code})")
            if r.status_code in (429, 503):
                backoff_s = max(backoff_s, 10.0)
            elif r.status_code == 200:
                results = (r.json() or {}).get("results") or []
                for item in results:
                    if use_unified and not _matches_recipient(item, target_addr):
                        continue
                    code = str(item.get("code") or "").strip()
                    src = str(item.get("from_addr") or item.get("sender") or "")
                    rcv_ts = _parse_mail_ts(item.get("received_at") or item.get("created_at"))
                    if rcv_ts is not None and rcv_ts < cutoff:
                        continue
                    if code and code.isdigit() and 4 <= len(code) <= 8 and _is_muse_sender(src):
                        return code, None
        except ValueError:
            raise
        except Exception:
            pass

        # 2. 兜底解析邮件正文（提取 magic link 或内置正则未命中的 OTP）
        try:
            if use_unified:
                list_url = f"{base}/api/unified/emails?to_addr={quote(target_addr, safe='')}&limit=5&offset=0"
            else:
                list_url = f"{base}/api/parsed_mails?limit=10&offset=0"
            r = requests.get(list_url, headers=headers, timeout=8)
            if r.status_code in (401, 403):
                label = "JWT" if use_jwt else "API Key"
                raise ValueError(f"One-Mail {label} 无效或无权访问 (HTTP {r.status_code})")
            if r.status_code in (429, 503):
                backoff_s = max(backoff_s, 10.0)
            elif r.status_code == 200:
                results = (r.json() or {}).get("results") or []
                for mail in results:
                    if use_unified and not _matches_recipient(mail, target_addr):
                        continue
                    rcv_ts = _parse_mail_ts(mail.get("received_at") or mail.get("created_at"))
                    if rcv_ts is not None and rcv_ts < cutoff:
                        continue
                    if use_unified:
                        mid = str(mail.get("id") or "").strip()
                        if not mid or mid in seen_ids:
                            continue
                        hint = f"{mail.get('from_addr') or ''} {mail.get('subject') or ''}".lower()
                        if not any(k in hint for k in ("muse", "meta", "hatch", "verification", "login", "code", "sign in", "confirm")):
                            seen_ids.add(mid)
                            continue
                        dr = requests.get(
                            f"{base}/api/unified/emails/{quote(mid, safe='')}",
                            headers=headers,
                            timeout=8,
                        )
                        if dr.status_code in (401, 403):
                            raise ValueError(f"One-Mail API Key 无权读取邮件详情 (HTTP {dr.status_code})")
                        if dr.status_code in (429, 503):
                            backoff_s = max(backoff_s, 10.0)
                            break
                        if dr.status_code != 200:
                            continue
                        seen_ids.add(mid)
                        detail = dr.json() or {}
                        if not _matches_recipient(detail, target_addr):
                            continue
                        code, link = _extract_muse_code_or_link(detail)
                    else:
                        code, link = _extract_muse_code_or_link(mail)
                    if code or link:
                        return code, link
        except ValueError:
            raise
        except Exception:
            pass

        time.sleep(min(backoff_s, max(0.2, deadline - time.monotonic())))
    return None, None
