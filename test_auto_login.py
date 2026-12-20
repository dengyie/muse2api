"""Tests for self-maintained Muse auto-login (credentials, unified One-Mail, store, circuit breaker, URL allowlist, batch tool)."""
from __future__ import annotations

import importlib.util
import os
import stat
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from auto_login import _allowed_muse_url, _harvest_cookies, run_auto_login
from config import Config
from credentials import (
    _extract_muse_code_or_link,
    _matches_recipient,
    _parse_mail_ts,
    fetch_code_api_otp,
    fetch_onemail_otp,
    generate_totp,
    mask_identifier,
    parse_code_link_url,
    public_auth_profile,
    seal_secret,
    unseal_secret,
    validate_code_api_url,
)
from store import Store


class _FakeResp:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeRequests:
    def __init__(self, handler):
        self._handler = handler
        self.calls: list[tuple[str, dict]] = []

    def get(self, url, headers=None, timeout=8, allow_redirects=True):
        self.calls.append((url, dict(headers or {})))
        return self._handler(url, headers or {})


class TestCredentials(unittest.TestCase):
    def test_seal_unseal_roundtrip_and_tamper(self):
        key = "test-master-key-32bytes-long-ok"
        ct = seal_secret("s3cr3t-pass!", key)
        self.assertTrue(ct.startswith("v1:"))
        self.assertNotIn("s3cr3t-pass!", ct)
        self.assertEqual(unseal_secret(ct, key), "s3cr3t-pass!")
        with self.assertRaises(ValueError):
            unseal_secret(ct, "wrong-key")
        with self.assertRaises(ValueError):
            unseal_secret(ct[:-2] + "AA", key)

    def test_totp_rfc6238_vector(self):
        secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
        self.assertEqual(generate_totp(secret, ts=59, digits=8), "94287082")
        self.assertEqual(len(generate_totp(secret, ts=59, digits=6)), 6)

    def test_public_auth_profile_redaction(self):
        prof = {
            "auth_type": "password",
            "identifier": "mango@example.com",
            "password_enc": "v1:secret:ct:mac",
            "totp_secret_enc": "v1:secret2:ct:mac",
            "onemail_jwt_enc": "v1:jwt:ct:mac",
            "onemail_base": "https://mail-api.mangoqwq.com",
            "auto_relogin": True,
            "needs_manual": False,
        }
        pub = public_auth_profile(prof)
        self.assertIsNotNone(pub)
        self.assertEqual(pub["identifier_masked"], "m***o@example.com")
        self.assertTrue(pub["has_password"])
        self.assertTrue(pub["has_totp"])
        self.assertTrue(pub["has_onemail"])
        self.assertEqual(pub["onemail_mode"], "jwt")
        self.assertFalse(pub["uses_global_onemail"])
        for forbidden in ("password_enc", "totp_secret_enc", "onemail_jwt_enc", "password"):
            self.assertNotIn(forbidden, pub)
        self.assertEqual(mask_identifier("ab@x.com"), "a***@x.com")

        unified_pub = public_auth_profile({
            "auth_type": "email_otp",
            "identifier": "acc01@dengyie.tech",
            "onemail_jwt_enc": "",
            "use_global_onemail": True,
            "onemail_base": "https://mail-api.mangoqwq.com",
        })
        self.assertFalse(unified_pub["has_onemail"])
        self.assertTrue(unified_pub["uses_global_onemail"])
        self.assertEqual(unified_pub["onemail_mode"], "unified")

    def test_extract_otp_and_magic_link(self):
        code, link = _extract_muse_code_or_link({
            "sender": "Muse <noreply@muse.ai>",
            "subject": "Your Muse verification code",
            "text": "Use code 482910 to sign in.",
        })
        self.assertEqual(code, "482910")
        self.assertIsNone(link)

        # OTP must win over footer login_alert link from Meta
        code_meta, link_meta = _extract_muse_code_or_link({
            "from_addr": "security@account.meta.com",
            "subject": "Your confirmation code",
            "text_body": "Your confirmation code is 739104. Not you? https://account.meta.com/login_alert/?id=1",
        })
        self.assertEqual(code_meta, "739104")
        self.assertIsNone(link_meta)

        code2, link2 = _extract_muse_code_or_link({
            "sender": "Muse <noreply@muse.ai>",
            "subject": "Sign in to Muse",
            "text": "Click https://muse.ai/auth/verify?token=abc123 to continue.",
        })
        self.assertIsNone(code2)
        self.assertEqual(link2, "https://muse.ai/auth/verify?token=abc123")

        # Meta magic link with HTML entity escaping
        code3, link3 = _extract_muse_code_or_link({
            "from_addr": "security@account.meta.com",
            "subject": "Verify your login",
            "html_body": '<a href="https://account.meta.com/verify?token=xyz&amp;ref=mail">Continue</a>',
        })
        self.assertIsNone(code3)
        self.assertEqual(link3, "https://account.meta.com/verify?token=xyz&ref=mail")

        # Reject evil / non-login links
        code4, link4 = _extract_muse_code_or_link({
            "from_addr": "security@account.meta.com",
            "subject": "Login alert",
            "text_body": "See https://evilmeta.com/login?t=1 and https://account.meta.com/unsubscribe?x=2",
        })
        self.assertIsNone(code4)
        self.assertIsNone(link4)

    def test_allowed_muse_url(self):
        self.assertTrue(_allowed_muse_url("https://muse.ai/auth/callback"))
        self.assertTrue(_allowed_muse_url("https://auth.muse.ai/login"))
        self.assertTrue(_allowed_muse_url("https://account.meta.com/verify?token=1"))
        self.assertTrue(_allowed_muse_url("https://auth.meta.com/login"))
        self.assertFalse(_allowed_muse_url("https://evilmuse.ai/login"))
        self.assertFalse(_allowed_muse_url("https://evilmeta.com/login"))
        self.assertFalse(_allowed_muse_url("https://account.meta.com.evil.com/login"))
        self.assertFalse(_allowed_muse_url("javascript:alert(1)"))

    def test_parse_mail_ts(self):
        ts1 = _parse_mail_ts("2026-11-25 10:15:00")
        ts2 = _parse_mail_ts("2026-11-25T10:15:00.123Z")
        self.assertIsNotNone(ts1)
        self.assertEqual(ts1, ts2)
        self.assertAlmostEqual(_parse_mail_ts(1740000000000), 1740000000.0)
        self.assertAlmostEqual(_parse_mail_ts("1740000000000"), 1740000000.0)
        self.assertAlmostEqual(_parse_mail_ts(1740000000), 1740000000.0)
        self.assertAlmostEqual(_parse_mail_ts("1740000000.5"), 1740000000.5)
        self.assertIsNone(_parse_mail_ts(True))
        self.assertIsNone(_parse_mail_ts(0))
        self.assertIsNone(_parse_mail_ts("bad"))

    def test_matches_recipient(self):
        self.assertTrue(_matches_recipient({"to_addr": "Alice@Dengyie.Tech"}, "alice@dengyie.tech"))
        self.assertTrue(_matches_recipient({"to_addr": "other@x.com", "alias": "alice@dengyie.tech"}, "alice@dengyie.tech"))
        self.assertTrue(_matches_recipient({"recipients": ["a@b.com", "alice@dengyie.tech"]}, "alice@dengyie.tech"))
        self.assertFalse(_matches_recipient({"to_addr": "bob@dengyie.tech"}, "alice@dengyie.tech"))
        self.assertTrue(_matches_recipient({}, "alice@dengyie.tech"))

    def test_fetch_onemail_unified_verifcodes_filters_stale_ms(self):
        now = 1790000100.0
        stale_ms = int((now - 120) * 1000)
        fresh_ms = int((now + 3) * 1000)

        def handler(url, headers):
            self.assertEqual(headers.get("Authorization"), "Bearer omk_readonly")
            if "/api/unified/verifcodes?" in url:
                self.assertIn("addr=acc01%40dengyie.tech", url)
                self.assertIn("fresh=5", url)
                return _FakeResp(200, {"results": [
                    {"code": "111111", "from_addr": "security@account.meta.com",
                     "to_addr": "acc01@dengyie.tech", "received_at": stale_ms},
                    {"code": "999999", "from_addr": "security@account.meta.com",
                     "to_addr": "other@dengyie.tech", "received_at": fresh_ms},
                    {"code": "654321", "from_addr": "security@account.meta.com",
                     "to_addr": "acc01@dengyie.tech", "received_at": fresh_ms},
                ]})
            raise AssertionError(f"unexpected URL: {url}")

        fake = _FakeRequests(handler)
        with mock.patch.dict(sys.modules, {"requests": fake}):
            code, link = fetch_onemail_otp(
                "https://mail-api.mangoqwq.com",
                "",
                since_ts=now,
                timeout=6.0,
                poll_interval=0.2,
                api_key="omk_readonly",
                email_addr="acc01@dengyie.tech",
            )
        self.assertEqual(code, "654321")
        self.assertIsNone(link)

    def test_fetch_onemail_unified_email_fallback_magic_link(self):
        now = 1790000200.0
        fresh_ms = int((now + 2) * 1000)
        detail_calls = {"n": 0}

        def handler(url, headers):
            if "/api/unified/verifcodes?" in url:
                return _FakeResp(200, {"results": []})
            if "/api/unified/emails?to_addr=" in url:
                self.assertIn("to_addr=acc02%40mangoqwq.tech", url)
                return _FakeResp(200, {"results": [
                    {"id": "m-old", "from_addr": "security@account.meta.com",
                     "to_addr": "acc02@mangoqwq.tech", "subject": "Verify login",
                     "received_at": int((now - 60) * 1000)},
                    {"id": "m-fresh", "from_addr": "security@account.meta.com",
                     "to_addr": "acc02@mangoqwq.tech", "subject": "Sign in to Muse",
                     "received_at": fresh_ms},
                ]})
            if "/api/unified/emails/m-fresh" in url:
                detail_calls["n"] += 1
                return _FakeResp(200, {
                    "id": "m-fresh",
                    "from_addr": "security@account.meta.com",
                    "to_addr": "acc02@mangoqwq.tech",
                    "subject": "Sign in to Muse",
                    "html_body": '<a href="https://account.meta.com/verify?token=t99&amp;a=1">Go</a>',
                })
            raise AssertionError(f"unexpected URL: {url}")

        fake = _FakeRequests(handler)
        with mock.patch.dict(sys.modules, {"requests": fake}):
            code, link = fetch_onemail_otp(
                "https://mail-api.mangoqwq.com",
                "",
                since_ts=now,
                timeout=6.0,
                poll_interval=0.2,
                api_key="omk_readonly",
                email_addr="acc02@mangoqwq.tech",
            )
        self.assertIsNone(code)
        self.assertEqual(link, "https://account.meta.com/verify?token=t99&a=1")
        self.assertEqual(detail_calls["n"], 1)

    def test_fetch_onemail_unified_auth_error_fast_fail(self):
        fake = _FakeRequests(lambda url, headers: _FakeResp(401, {}))
        with mock.patch.dict(sys.modules, {"requests": fake}):
            with self.assertRaises(ValueError):
                fetch_onemail_otp(
                    "https://mail-api.mangoqwq.com",
                    "",
                    since_ts=time.time(),
                    timeout=5.0,
                    api_key="bad_key",
                    email_addr="a@dengyie.tech",
                )

    def test_fetch_onemail_missing_credentials(self):
        with self.assertRaises(ValueError):
            fetch_onemail_otp("https://mail-api.mangoqwq.com", "", since_ts=time.time())

    def test_code_api_url_validation_and_parsing(self):
        self.assertEqual(
            validate_code_api_url("https://mail.example.com/code-api/latest"),
            "https://mail.example.com/code-api/latest",
        )
        for bad in (
            "http://mail.example.com/code-api/latest",
            "https://127.0.0.1/code-api/latest",
            "https://10.0.0.1/code-api/latest",
            "https://192.168.1.1/code-api/latest",
            "https://169.254.169.254/latest",
            "https://localhost/code-api/latest",
        ):
            with self.assertRaises(ValueError, msg=bad):
                validate_code_api_url(bad)
        api_url, tok = parse_code_link_url("https://mail.example.com/code#AbCdEfGhIjKlMnOpQrStUvWx")
        self.assertEqual(api_url, "https://mail.example.com/code-api/latest")
        self.assertEqual(tok, "AbCdEfGhIjKlMnOpQrStUvWx")
        api_url2, tok2 = parse_code_link_url("https://musecdk.help/mail/AbCdEfGhIjKlMnOpQrStUvWx")
        self.assertEqual(api_url2, "https://musecdk.help/api/mail/")
        self.assertEqual(tok2, "AbCdEfGhIjKlMnOpQrStUvWx")
        with self.assertRaises(ValueError):
            parse_code_link_url("https://mail.example.com/code#short")

    def test_fetch_code_api_otp_path_mode(self):
        now = 1797696000.0
        fresh_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now + 2))
        old_str = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(now - 3600))

        def handler(url, headers):
            self.assertEqual(url, "https://musecdk.help/api/mail/tokPath_123456789012")
            self.assertNotIn("Authorization", headers)
            return _FakeResp(200, {
                "ok": True,
                "email": "u2@riskearn.com",
                "messages": [
                    {"from": "notification@email.meta.com", "subject": "Welcome", "received_at": old_str, "text": "code 111111", "otp_code": "111111"},
                    {"from": "notification@email.meta.com", "subject": "Your code", "received_at": fresh_str, "text": "Use code 884422 to sign in.", "otp_code": ""},
                ],
            })

        fake = _FakeRequests(handler)
        with mock.patch.dict(sys.modules, {"requests": fake}):
            code, link = fetch_code_api_otp(
                "https://musecdk.help/api/mail/",
                "tokPath_123456789012",
                since_ts=now,
                timeout=6.0,
                poll_interval=0.2,
                email_addr="u2@riskearn.com",
            )
        self.assertEqual(code, "884422")
        self.assertIsNone(link)

    def test_fetch_code_api_otp_fresh_stale_mismatch_and_auth(self):
        now = 1797681800.0
        # 1. Stale code ignored, then fresh code returned
        seq = [
            _FakeResp(200, {
                "address": "u1@gmailcomicics.fun",
                "latest": {"code": "111111", "source": "Meta <security@account.meta.com>",
                           "received_at": "2026-12-18T08:31:37Z"},
            }),
            _FakeResp(200, {
                "address": "u1@gmailcomicics.fun",
                "latest": {"code": "654321", "source": "Meta <notification@email.meta.com>",
                           "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + 2))},
            }),
        ]
        idx = {"i": 0}

        def handler(url, headers):
            self.assertEqual(headers.get("Authorization"), "Bearer tok_xyz")
            r = seq[min(idx["i"], len(seq) - 1)]
            idx["i"] += 1
            return r

        fake = _FakeRequests(handler)
        with mock.patch.dict(sys.modules, {"requests": fake}):
            code, link = fetch_code_api_otp(
                "https://mail.gmailcomicics.fun/code-api/latest",
                "tok_xyz",
                since_ts=now,
                timeout=6.0,
                poll_interval=0.2,
                email_addr="u1@gmailcomicics.fun",
            )
        self.assertEqual(code, "654321")
        self.assertIsNone(link)

        # 2. Mismatched mailbox address fails fast
        fake_mm = _FakeRequests(lambda u, h: _FakeResp(200, {"address": "other@gmailcomicics.fun", "latest": None}))
        with mock.patch.dict(sys.modules, {"requests": fake_mm}):
            with self.assertRaises(ValueError):
                fetch_code_api_otp(
                    "https://mail.gmailcomicics.fun/code-api/latest", "tok_xyz",
                    since_ts=now, email_addr="u1@gmailcomicics.fun",
                )

        # 3. 401 fails fast
        fake_401 = _FakeRequests(lambda u, h: _FakeResp(401, {}))
        with mock.patch.dict(sys.modules, {"requests": fake_401}):
            with self.assertRaises(ValueError):
                fetch_code_api_otp(
                    "https://mail.gmailcomicics.fun/code-api/latest", "bad_tok",
                    since_ts=now, email_addr="u1@gmailcomicics.fun",
                )

    def test_public_auth_profile_code_api_redaction(self):
        pub = public_auth_profile({
            "auth_type": "email_otp",
            "identifier": "u1@gmailcomicics.fun",
            "code_api_url": "https://mail.gmailcomicics.fun/code-api/latest",
            "code_api_token_enc": "v1:secret:ct:mac",
        })
        self.assertTrue(pub["has_code_api"])
        self.assertEqual(pub["onemail_mode"], "code_api")
        self.assertEqual(pub["code_api_host"], "mail.gmailcomicics.fun")
        self.assertFalse(pub["uses_global_onemail"])
        self.assertNotIn("code_api_token_enc", pub)
        self.assertNotIn("code_api_url", pub)


class TestAutoLoginGuards(unittest.TestCase):
    def test_require_proxy_fails_closed_before_engine_start(self):
        key = "test-master-key-32bytes-long-ok"
        started = {"called": False}
        fake_engine = types.SimpleNamespace(
            browser=None,
            start=lambda: started.__setitem__("called", True),
        )
        prof = {
            "auth_type": "email_otp",
            "identifier": "acc01@dengyie.tech",
            "password_enc": "",
            "totp_secret_enc": "",
            "onemail_jwt_enc": "",
            "onemail_base": "https://mail-api.mangoqwq.com",
        }
        res = run_auto_login(
            fake_engine,
            {"id": "a1", "proxy": None},
            prof,
            key,
            onemail_api_key="omk_readonly",
            require_proxy=True,
        )
        self.assertFalse(res.ok)
        self.assertEqual(res.stage, "proxy_required")
        self.assertFalse(started["called"])

    def test_email_otp_accepts_global_api_key_without_jwt(self):
        key = "test-master-key-32bytes-long-ok"
        fake_engine = types.SimpleNamespace(browser=None, start=lambda: None)
        prof = {
            "auth_type": "email_otp",
            "identifier": "acc01@dengyie.tech",
            "password_enc": "",
            "totp_secret_enc": "",
            "onemail_jwt_enc": "",
            "onemail_base": "https://mail-api.mangoqwq.com",
        }
        # Without JWT and without global key -> init failure
        res_no_key = run_auto_login(fake_engine, {"id": "a1"}, prof, key)
        self.assertEqual(res_no_key.stage, "init")
        # With global key -> passes init check and reaches browser check
        res_with_key = run_auto_login(
            fake_engine, {"id": "a1"}, prof, key, onemail_api_key="omk_readonly"
        )
        self.assertEqual(res_with_key.stage, "browser")

    def test_harvest_cookies_uses_browser_target_for_context_id(self):
        calls = []

        class FakeCDP:
            def __init__(self, name):
                self.name = name

            def send(self, method, params=None):
                calls.append((self.name, method, params))
                return {"result": {"cookies": [
                    {"domain": ".muse.ai", "name": "hatch_sess", "value": "tok_v", "expires": 1800000000},
                    {"domain": ".other.com", "name": "ignore", "value": "x", "expires": -1},
                ]}}

        page = FakeCDP("page")
        browser = FakeCDP("browser")
        cookies, exp = _harvest_cookies(page, "ctx-1", browser=browser)
        self.assertEqual(cookies, {"hatch_sess": "tok_v"})
        self.assertEqual(exp, {"hatch_sess": 1800000000})
        self.assertEqual(calls, [("browser", "Storage.getCookies", {"browserContextId": "ctx-1"})])

        calls.clear()
        cookies2, _ = _harvest_cookies(page)
        self.assertEqual(cookies2, {"hatch_sess": "tok_v"})
        self.assertEqual(calls, [("page", "Storage.getCookies", None)])

    def test_auto_login_hydration_and_selector_guards(self):
        src = Path(__file__).with_name("auto_login.py").read_text(encoding="utf-8")
        self.assertIn("browser=engine.browser", src)
        self.assertIn("_has_visible_login_input(page)", src)
        self.assertIn("_continue_button_state(page)", src)
        self.assertIn("behavior: 'instant'", src)
        self.assertIn('autocomplete*="username"', src)
        self.assertIn("fallback_types=(\"text\", \"email\")", src)
        self.assertIn("prefer_continue_only=", src)
        self.assertIn("allow_unmount=True", src)
        self.assertIn('stage="otp_fill_failed"', src)

    def test_app_py_fail_closed_and_unified_key_wiring(self):
        src = Path(__file__).with_name("app.py").read_text(encoding="utf-8")
        self.assertIn("TetherPool 出口获取失败，已拒绝无代理直连登录", src)
        self.assertIn("onemail_api_key=CFG.onemail_api_key", src)
        self.assertIn("require_proxy=tetherpool.enabled()", src)
        self.assertIn('prof["use_global_onemail"]', src)


class TestStoreAuthProfile(unittest.TestCase):
    def test_pending_account_and_auth_profile_lifecycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(base_dir=tmp)
            cfg.ensure_dirs()
            st = Store(cfg)
            prof = {
                "auth_type": "email_otp",
                "identifier": "user@mangoqwq.com",
                "password_enc": "",
                "totp_secret_enc": "",
                "onemail_base": "https://mail-api.mangoqwq.com",
                "onemail_jwt_enc": "v1:a:b:c",
                "auto_relogin": True,
                "needs_manual": False,
            }
            acc = st.add_pending_account(label="acc-otp", auth_profile=prof)
            aid = acc["id"]
            pub = st.public_account(acc)
            self.assertEqual(pub["auth_profile"]["auth_type"], "email_otp")
            self.assertNotIn("onemail_jwt_enc", str(pub))

            st.record_relogin_result(aid, False, error="checkpoint", needs_manual=True)
            updated = st.get_account(aid)
            self.assertTrue(updated["auth_profile"]["needs_manual"])
            self.assertGreater(updated["auth_profile"]["last_relogin_at"], int(time.time()) - 10)

            st.record_relogin_result(aid, True)
            updated2 = st.get_account(aid)
            self.assertFalse(updated2["auth_profile"]["needs_manual"])
            self.assertTrue(updated2["auth_profile"]["last_relogin_ok"])

            st.clear_auth_profile(aid)
            self.assertIsNone(st.get_account(aid).get("auth_profile"))

    def test_find_by_hatch_sess_and_identifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(base_dir=tmp)
            cfg.ensure_dirs()
            st = Store(cfg)
            a1 = st.add_account({"hatch_sess": "sess_abc"}, label="a1")
            st.set_auth_profile(a1["id"], {"identifier": "User@Example.com", "auth_type": "password"})
            a2 = st.add_pending_account(label="a2")
            self.assertEqual(st.find_by_hatch_sess("sess_abc", exclude_aid=a2["id"])["id"], a1["id"])
            self.assertIsNone(st.find_by_hatch_sess("sess_abc", exclude_aid=a1["id"]))
            self.assertEqual(st.find_by_identifier("user@example.com")["id"], a1["id"])
            self.assertIsNone(st.find_by_identifier("other@example.com"))


class TestBatchImportTool(unittest.TestCase):
    def _load_tool(self):
        tool_path = Path(__file__).with_name("tools") / "batch_import_muse.py"
        spec = importlib.util.spec_from_file_location("batch_import_muse", tool_path)
        mod = importlib.util.module_from_spec(spec)
        assert spec and spec.loader
        spec.loader.exec_module(mod)
        return mod

    def test_csv_normalize_and_state_file_permissions(self):
        mod = self._load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "accounts.csv"
            csv_path.write_text(
                "email,password,region\n"
                "otp1@dengyie.tech,,us\n"
                "pw1@mangoqwq.tech,s3cr3t!pw,sg\n",
                encoding="utf-8",
            )
            rows = mod.load_rows(csv_path)
            self.assertEqual(len(rows), 2)
            id1, p1 = mod.normalize_row(rows[0], 1)
            self.assertEqual(id1, "otp1@dengyie.tech")
            self.assertEqual(p1["auth_type"], "email_otp")
            self.assertEqual(p1["label"], "otp1")
            self.assertEqual(p1["region"], "us")
            id2, p2 = mod.normalize_row(rows[1], 2)
            self.assertEqual(id2, "pw1@mangoqwq.tech")
            self.assertEqual(p2["auth_type"], "password")
            self.assertEqual(p2["password"], "s3cr3t!pw")

            state_path = Path(tmp) / "state.jsonl"
            mod.append_state(state_path, {"id_hash": mod.id_hash(id2), "status": "ok"})
            mode = stat.S_IMODE(os.stat(state_path).st_mode)
            self.assertEqual(mode, 0o600)
            self.assertNotIn("s3cr3t!pw", state_path.read_text(encoding="utf-8"))

            rc = mod.main(["--input", str(csv_path), "--state", str(state_path), "--dry-run"])
            self.assertEqual(rc, 0)

    def test_txt_code_url_and_password_lines(self):
        mod = self._load_tool()
        with tempfile.TemporaryDirectory() as tmp:
            txt_path = Path(tmp) / "accounts.txt"
            tok = "AbCdEfGhIjKlMnOpQrStUvWxYz01234567890123456"
            txt_path.write_text(
                "# comment\n"
                f"邮箱：u1@gmailcomicics.fun-https://mail.gmailcomicics.fun/code#{tok}\n"
                f"u2@gmailcomicics.fun | https://mail.gmailcomicics.fun/code#{tok}\n"
                "u3@dengyie.tech\n"
                "u4@mangoqwq.tech | p@ssw0rd | JBSWY3DPEHPK3PXP\n",
                encoding="utf-8",
            )
            rows = mod.load_rows(txt_path)
            self.assertEqual(len(rows), 4)
            _, p1 = mod.normalize_row(rows[0], 1)
            self.assertEqual(p1["auth_type"], "email_otp")
            self.assertEqual(p1["code_api_url"], "https://mail.gmailcomicics.fun/code-api/latest")
            self.assertEqual(p1["code_api_token"], tok)
            _, p2 = mod.normalize_row(rows[1], 2)
            self.assertEqual(p2["code_api_token"], tok)
            _, p3 = mod.normalize_row(rows[2], 3)
            self.assertEqual(p3["auth_type"], "email_otp")
            self.assertNotIn("code_api_token", p3)
            _, p4 = mod.normalize_row(rows[3], 4)
            self.assertEqual(p4["auth_type"], "password")
            self.assertEqual(p4["totp_secret"], "JBSWY3DPEHPK3PXP")
            rc = mod.main(["--input", str(txt_path), "--dry-run"])
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
