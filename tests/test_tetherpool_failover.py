"""Tests for TetherPool multi-endpoint HA failover and recovery."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
HOME = tempfile.TemporaryDirectory(prefix="muse-tp-ha-test-")
os.environ.setdefault("MUSE2API_HOME", HOME.name)
os.environ.setdefault("MUSE2API_PROFILE_ROOT", HOME.name)
os.environ.setdefault("MUSE2API_KEY", "test-only")

from config import CFG  # noqa: E402
import tetherpool  # noqa: E402
from tetherpool import TetherPoolClient  # noqa: E402


class _FakeResp:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def raise_for_status(self):
        if self.status_code >= 400:
            err = requests.HTTPError(f"HTTP {self.status_code}")
            err.response = self
            raise err

    def json(self):
        return self._payload


def _node(node_name="aws-tokyo-warp-01", region="tokyo", exit_ip="13.112.1.2"):
    return {
        "node_name": node_name,
        "region": region,
        "exit_ip": exit_ip,
        "egress_type": "warp_ipv6",
        "allocated_at": 1700000000,
    }


class TetherPoolFailoverTests(unittest.TestCase):
    def setUp(self):
        self._orig = {
            "tetherpool_enabled": CFG.tetherpool_enabled,
            "tetherpool_url": CFG.tetherpool_url,
            "tetherpool_gateway": CFG.tetherpool_gateway,
            "tetherpool_fallback_url": CFG.tetherpool_fallback_url,
            "tetherpool_fallback_gateway": CFG.tetherpool_fallback_gateway,
            "tetherpool_password": CFG.tetherpool_password,
            "tetherpool_gateway_password": CFG.tetherpool_gateway_password,
        }
        CFG.tetherpool_enabled = True
        CFG.tetherpool_url = "http://primary:9100/"
        CFG.tetherpool_gateway = "http://primary:9101/"
        CFG.tetherpool_fallback_url = "http://fallback:9100/"
        CFG.tetherpool_fallback_gateway = "http://fallback:9101/"
        CFG.tetherpool_password = "svc-secret"
        CFG.tetherpool_gateway_password = "gw-secret"

    def tearDown(self):
        for k, v in self._orig.items():
            setattr(CFG, k, v)

    def test_endpoints_and_is_managed_recognizes_fallback_gateway(self):
        self.assertEqual(
            tetherpool.endpoints(),
            [("http://primary:9100", "http://primary:9101"),
             ("http://fallback:9100", "http://fallback:9101")],
        )
        self.assertTrue(tetherpool.is_managed({"server": "http://primary:9101/"}))
        self.assertTrue(tetherpool.is_managed({"server": "http://fallback:9101/"}))
        self.assertFalse(tetherpool.is_managed({"server": "http://other:9101/"}))

        # Also accepts comma-separated primary URLs without separate fallback vars
        CFG.tetherpool_url = "http://p1:9100, http://p2:9100"
        CFG.tetherpool_gateway = "http://p1:9101, http://p2:9101"
        CFG.tetherpool_fallback_url = ""
        CFG.tetherpool_fallback_gateway = ""
        self.assertEqual(
            tetherpool.endpoints(),
            [("http://p1:9100", "http://p1:9101"),
             ("http://p2:9100", "http://p2:9101")],
        )

    def test_failover_on_primary_outage_and_exit_count_uses_active_endpoint(self):
        tp = TetherPoolClient()
        calls = []

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            calls.append((method, url, kw.get("params"), kw.get("json")))
            if url.startswith("http://primary:9100"):
                raise requests.ConnectionError("primary down")
            if url == "http://fallback:9100/v1/allocation/acquire":
                self.assertIn("avoid_cidr", kw.get("params") or {})
                return _FakeResp(200, _node("huawei-sg-warp-11", "sg", "18.1.2.3"))
            if url == "http://fallback:9100/v1/allocation/accounts":
                return _FakeResp(200, [{"exit_ip": "18.1.2.3"}])
            raise AssertionError(f"unexpected url {url}")

        with patch("tetherpool.requests.request", side_effect=fake_request):
            proxy = tp.acquire("acc1")
            self.assertIsNotNone(proxy)
            self.assertEqual(proxy["server"], "http://fallback:9101/")
            self.assertEqual(proxy["password"], "gw-secret")
            self.assertEqual(proxy["_binding"]["endpoint_url"], "http://fallback:9100")
            self.assertTrue(tetherpool.is_managed(proxy))

            # Second account skips cooled-down primary cleanly (only 1 acquire call)
            calls.clear()
            proxy2 = tp.acquire("acc2")
            self.assertIsNotNone(proxy2)
            self.assertEqual(proxy2["server"], "http://fallback:9101/")
            self.assertEqual(
                [u for _, u, _, _ in calls],
                ["http://fallback:9100/v1/allocation/acquire",
                 "http://fallback:9100/v1/allocation/accounts"],
            )

        st = tp.status()
        self.assertTrue(st["control_plane_alive"])
        self.assertFalse(st["primary_alive"])
        self.assertEqual(st["control_plane"], "http://fallback:9100")
        self.assertEqual(st["gateway"], "http://fallback:9101")

    def test_consecutive_gateway_errors_failover_even_when_primary_ctl_replies_200(self):
        tp = TetherPoolClient()
        battery_calls = []

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            if url == "http://primary:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("azure-india-warp-14", "india", "20.1.1.1"))
            if url == "http://fallback:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("aws-tokyo-warp-22", "tokyo", "13.2.2.2"))
            if url.endswith("/v1/allocation/accounts"):
                return _FakeResp(200, [])
            if url.endswith("/v1/battery/event"):
                battery_calls.append((url, kw.get("json")))
                return _FakeResp(200, {"ok": True})
            raise AssertionError(f"unexpected url {url}")

        with patch("tetherpool.requests.request", side_effect=fake_request):
            # 1) Initial bind lands on primary
            p0 = tp.acquire("acc1")
            self.assertEqual(p0["server"], "http://primary:9101/")

            # 2) First MuseProxyError rebinds on primary first (could be a single dead exit)
            p1 = tp.acquire("acc1", force=True)
            self.assertEqual(p1["server"], "http://primary:9101/")
            tp.report_proxy_error("acc1")

            # 3) Second immediate MuseProxyError -> primary gateway itself suspected -> failover!
            p2 = tp.acquire("acc1", force=True)
            self.assertEqual(p2["server"], "http://fallback:9101/")
            tp.report_proxy_error("acc1")

        # Crucial: the battery error triggered when migrating off primary MUST target primary!
        self.assertEqual(len(battery_calls), 2)
        self.assertEqual(battery_calls[1][0], "http://primary:9100/v1/battery/event")
        self.assertEqual(battery_calls[1][1]["node_name"], "azure-india-warp-14")

    def test_cn_ban_still_fails_closed_when_both_endpoints_return_cn(self):
        tp = TetherPoolClient()

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            if url.endswith("/v1/allocation/acquire"):
                return _FakeResp(200, _node("home-win-native-v4", "cn", "183.193.163.1"))
            if url.endswith("/v1/allocation/release"):
                return _FakeResp(200, {})
            raise AssertionError(f"unexpected url {url}")

        with patch("tetherpool.requests.request", side_effect=fake_request):
            got = tp.acquire("acc-cn")
        self.assertIsNone(got)
        self.assertIsNone(tp.cached_binding("acc-cn"))

    def test_probe_and_recovery_to_primary(self):
        tp = TetherPoolClient()
        primary_up = {"ok": False}

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            if url.startswith("http://primary:9100") and not primary_up["ok"]:
                raise requests.Timeout("primary timeout")
            if url == "http://primary:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("primary-sg", "sg", "18.9.9.9"))
            if url == "http://fallback:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("fallback-sg", "sg", "18.8.8.8"))
            return _FakeResp(200, [])

        def fake_get(url, timeout=4.0, headers=None):
            if url == "http://primary:9100/health":
                if not primary_up["ok"]:
                    raise requests.ConnectionError("down")
                return _FakeResp(200, {"status": "ok"})
            if url == "http://fallback:9100/health":
                return _FakeResp(200, {"status": "ok"})
            raise AssertionError(f"unexpected {url}")

        with patch("tetherpool.requests.request", side_effect=fake_request), \
             patch("tetherpool.requests.get", side_effect=fake_get):
            p1 = tp.acquire("acc1")
            self.assertEqual(p1["server"], "http://fallback:9101/")

            health = tp.probe_endpoints()
            self.assertEqual(health, {"http://primary:9100": False, "http://fallback:9100": True})

            # Primary comes back up; probe clears cooldown and new accounts use primary again
            primary_up["ok"] = True
            health2 = tp.probe_endpoints()
            self.assertEqual(health2, {"http://primary:9100": True, "http://fallback:9100": True})
            p2 = tp.acquire("acc2")
            self.assertEqual(p2["server"], "http://primary:9101/")
            # Subsequent probe_endpoints() must NOT overwrite active endpoint to fallback-1!
            tp.probe_endpoints()
            st_after = tp.status()
            self.assertEqual(st_after["control_plane"], "http://primary:9100")
            self.assertTrue(st_after["endpoints"][0]["active"])
            self.assertFalse(st_after["endpoints"][1]["active"])
            # Existing acc1 keeps sticky cached binding on fallback without needless churn
            self.assertEqual(tp.acquire("acc1", only_if_missing=True)["server"], "http://fallback:9101/")

    def test_heartbeat_migrates_cached_account_when_primary_dies(self):
        import asyncio
        import app

        tp = TetherPoolClient()
        primary_up = {"ok": True}

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            if url.startswith("http://primary:9100") and not primary_up["ok"]:
                raise requests.ConnectionError("primary dead")
            if url == "http://primary:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("primary-sg", "sg", "18.9.9.9"))
            if url == "http://fallback:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("fallback-sg", "sg", "18.8.8.8"))
            return _FakeResp(200, [])

        def fake_get(url, timeout=4.0, headers=None):
            if url == "http://primary:9100/health":
                if not primary_up["ok"]:
                    raise requests.ConnectionError("down")
                return _FakeResp(200, {"status": "ok"})
            if url == "http://fallback:9100/health":
                return _FakeResp(200, {"status": "ok"})
            raise AssertionError(f"unexpected {url}")

        with patch("tetherpool.requests.request", side_effect=fake_request), \
             patch("tetherpool.requests.get", side_effect=fake_get), \
             patch.object(app, "TP", tp):
            p0 = tp.acquire("acc-hb")
            self.assertEqual(p0["server"], "http://primary:9101/")
            fake_acc = {"id": "acc-hb", "proxy": p0, "binding": p0["_binding"]}
            updates = []

            with patch.object(app.store, "thaw_due_accounts", return_value=[]), \
                 patch.object(app.store, "list_accounts", return_value=[fake_acc]), \
                 patch.object(app.store, "update_account",
                              side_effect=lambda aid, **kw: updates.append((aid, kw))):
                # 1) Primary healthy -> cached account stays sticky (no update)
                asyncio.run(app._tetherpool_heartbeat_once())
                self.assertEqual(updates, [])

                # 2) Primary goes down -> heartbeat probes, detects, migrates to fallback!
                primary_up["ok"] = False
                asyncio.run(app._tetherpool_heartbeat_once())
                self.assertEqual(len(updates), 1)
                self.assertEqual(updates[0][0], "acc-hb")
                self.assertEqual(updates[0][1]["proxy"]["server"], "http://fallback:9101/")
                self.assertEqual(updates[0][1]["binding"]["endpoint_url"], "http://fallback:9100")

    def test_cross_account_gateway_failover_and_skip_dead_ctl_battery_report(self):
        tp = TetherPoolClient()
        battery_calls = []

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            if url == "http://primary:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("azure-india-warp-14", "india", "20.1.1.1"))
            if url == "http://fallback:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("aws-tokyo-warp-22", "tokyo", "13.2.2.2"))
            if url.endswith("/v1/allocation/accounts"):
                return _FakeResp(200, [])
            if url.endswith("/v1/battery/event"):
                battery_calls.append(url)
                return _FakeResp(200, {"ok": True})
            raise AssertionError(f"unexpected url {url}")

        with patch("tetherpool.requests.request", side_effect=fake_request):
            pa = tp.acquire("accA")
            pb = tp.acquire("accB")
            pc = tp.acquire("accC")
            self.assertEqual(pa["server"], "http://primary:9101/")
            self.assertEqual(pb["server"], "http://primary:9101/")
            self.assertEqual(pc["server"], "http://primary:9101/")

            # 1) accA fails once -> force rebind on primary (ep_gw_fail_streak=1)
            pa2 = tp.acquire("accA", force=True)
            self.assertEqual(pa2["server"], "http://primary:9101/")

            # 2) Rotation moves to accB -> hits gateway error -> cross-account streak triggers immediate failover!
            pb2 = tp.acquire("accB", force=True)
            self.assertEqual(pb2["server"], "http://fallback:9101/")
            # 3) Next rotation account accC sees primary in cooldown BEFORE wasting a generation attempt!
            self.assertTrue(tp.proxy_on_cooled_endpoint(pc))
            self.assertFalse(tp.proxy_on_cooled_endpoint(pb2))

            # mark_proxy_ok clears fallback streak cleanly
            tp.mark_proxy_ok("accB")

        # Simulate primary control plane transport outage -> battery report skips dead primary immediately
        tp2 = TetherPoolClient()
        dead_battery = []

        def fake_dead(method, url, timeout=12.0, headers=None, **kw):
            if url.startswith("http://primary:9100"):
                raise requests.ConnectionError("dead")
            if url == "http://fallback:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("aws-tokyo-warp-22", "tokyo", "13.2.2.2"))
            if url.endswith("/v1/allocation/accounts"):
                return _FakeResp(200, [])
            if url.endswith("/v1/battery/event"):
                dead_battery.append(url)
                return _FakeResp(200, {})
            raise AssertionError(f"unexpected {url}")

        with patch("tetherpool.requests.request", side_effect=fake_dead):
            # Bind on primary first by cheating _bindings to mimic previously bound account before outage
            tp2._bindings["accD"] = {
                "data": _node(), "proxy": {"server": "http://primary:9101/"},
                "endpoint_url": "http://primary:9100", "gateway": "http://primary:9101",
            }
            got = tp2.acquire("accD", force=True)
            self.assertEqual(got["server"], "http://fallback:9101/")
            tp2.report_proxy_error("accD")
        self.assertEqual(dead_battery, [])

    def test_safe_chat_stream_rebinds_and_retries_on_proxy_error(self):
        import app
        from engine import MuseProxyError

        fake_acc = {
            "id": "acc-chat",
            "label": "chat-1",
            "cookies": {"hatch_sess": "fake"},
            "proxy": {"server": "http://primary:9101/", "username": "u", "password": "p"},
            "binding": {"node_id": "n1", "region": "sg", "endpoint_url": "http://primary:9100"},
        }
        stream_calls = {"n": 0}
        rebind_calls = []

        def fake_chat_stream(cookies, prompt, expires, timeout, account_id=None, stop_event=None):
            stream_calls["n"] += 1
            if stream_calls["n"] == 1:
                raise MuseProxyError("proxy tunnel failed")
            yield "OK"

        class _FakeChatPool:
            def acquire(self, account_id=None, rotate=False, force_rotate=False, timeout=None, **kw):
                return dict(fake_acc)

            def release(self, aid):
                pass

        with patch.object(app, "GEN_LOCK", __import__("threading").Lock()), \
             patch.object(app, "ACCOUNT_POOL", _FakeChatPool()), \
             patch.object(app.store, "get_account", return_value=dict(fake_acc)), \
             patch.object(app.store, "touch_keepalive"), \
             patch.object(app.store, "mark"), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies", return_value=None), \
             patch.object(app, "_rebind_on_proxy_error",
                          side_effect=lambda aid, acc: (rebind_calls.append(aid) or dict(fake_acc))), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "close_current_page"), \
             patch.object(app.engine, "chat_stream", side_effect=fake_chat_stream):
            chunks = list(app.safe_chat_stream(
                fake_acc["cookies"], "hi", None, 30, fake_acc["id"]
            ))
        self.assertEqual(chunks, ["OK"])
        self.assertEqual(stream_calls["n"], 2)
        self.assertEqual(rebind_calls, ["acc-chat"])

    def test_safe_chat_stream_gateway_half_failure_three_step_failover(self):
        import app
        from engine import MuseProxyError

        tp = TetherPoolClient()
        acc1 = {
            "id": "c-acc1", "label": "c1", "cookies": {"hatch_sess": "a"},
            "proxy": {"server": "http://primary:9101/", "username": "u1", "password": "p"},
            "binding": {"node_id": "n1", "region": "sg", "endpoint_url": "http://primary:9100"},
        }
        acc2 = {
            "id": "c-acc2", "label": "c2", "cookies": {"hatch_sess": "b"},
            "proxy": {"server": "http://primary:9101/", "username": "u2", "password": "p"},
            "binding": {"node_id": "n1", "region": "sg", "endpoint_url": "http://primary:9100"},
        }
        accounts = {"c-acc1": dict(acc1), "c-acc2": dict(acc2)}

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            if url == "http://primary:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("primary-gw-broken", "sg", "18.1.1.1"))
            if url == "http://fallback:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("fallback-healthy", "tokyo", "13.3.3.3"))
            if url.endswith("/v1/allocation/accounts"):
                return _FakeResp(200, [])
            if url.endswith("/v1/allocation/release") or url.endswith("/v1/battery/event"):
                return _FakeResp(200, {"ok": True})
            raise AssertionError(f"unexpected {url}")

        class _TwoAccPool:
            def __init__(self):
                self.rot = 0

            def acquire(self, account_id=None, rotate=False, force_rotate=False, timeout=None, **kw):
                if account_id:
                    return dict(accounts[account_id])
                self.rot += 1
                aid = "c-acc2" if self.rot % 2 == 1 else "c-acc1"
                return dict(accounts[aid])

            def release(self, aid):
                pass

        def fake_update(aid, **kw):
            accounts[aid].update({k: v for k, v in kw.items() if v is not None})
            return dict(accounts[aid])

        attempts_seen = []

        def fake_chat_stream(cookies, prompt, expires, timeout, account_id=None, stop_event=None):
            px = app._account_proxy(accounts[account_id])
            attempts_seen.append((account_id, px.get("server")))
            if px.get("server") == "http://primary:9101/":
                raise MuseProxyError("primary gateway 407")
            yield "OK-FALLBACK"

        with patch("tetherpool.requests.request", side_effect=fake_request), \
             patch.object(app, "TP", tp), \
             patch.object(app, "GEN_LOCK", __import__("threading").Lock()), \
             patch.object(app, "ACCOUNT_POOL", _TwoAccPool()), \
             patch.object(app.store, "get_account", side_effect=lambda aid: dict(accounts[aid])), \
             patch.object(app.store, "update_account", side_effect=fake_update), \
             patch.object(app.store, "touch_keepalive"), \
             patch.object(app.store, "mark"), \
             patch.object(app, "_renew_and_persist", return_value=None), \
             patch.object(app, "_sync_cookies", return_value=None), \
             patch.object(app.engine, "start"), \
             patch.object(app.engine, "close_current_page"), \
             patch.object(app.engine, "chat_stream", side_effect=fake_chat_stream):
            tp.acquire("c-acc1")
            tp.acquire("c-acc2")
            chunks = list(app.safe_chat_stream(
                acc1["cookies"], "hi", None, 30, "c-acc1"
            ))
        self.assertEqual(chunks, ["OK-FALLBACK"])
        # 3-step recovery: c-acc1 (primary) -> c-acc2 (primary triggers cross-acc failover) -> c-acc1 (pre-swapped to fallback)
        self.assertEqual(
            attempts_seen,
            [("c-acc1", "http://primary:9101/"),
             ("c-acc2", "http://primary:9101/"),
             ("c-acc1", "http://fallback:9101/")],
        )

    def test_migration_and_delete_release_across_endpoints_and_bindings_count(self):
        tp = TetherPoolClient()
        releases = []

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            if url == "http://primary:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("p-node", "sg", "18.1.1.1"))
            if url == "http://fallback:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("f-node", "tokyo", "13.2.2.2"))
            if url.endswith("/v1/allocation/accounts"):
                return _FakeResp(200, [])
            if url.endswith("/v1/allocation/release"):
                releases.append((url, (kw.get("params") or {}).get("account_id")))
                return _FakeResp(200, {"success": True})
            raise AssertionError(f"unexpected {url}")

        with patch("tetherpool.requests.request", side_effect=fake_request):
            tp.acquire("a1")
            tp.acquire("a2")
            # Force gateway-streak migration of a1 onto fallback while primary :9100 is still alive
            tp.acquire("a1", force=True)
            tp.acquire("a1", force=True)
            # Migration must best-effort release a1 on primary
            self.assertIn(("http://primary:9100/v1/allocation/release", "a1"), releases)

            st = tp.status()
            counts = {row["url"]: row["bindings_count"] for row in st["endpoints"]}
            self.assertEqual(counts, {"http://primary:9100": 1, "http://fallback:9100": 1})

            releases.clear()
            ok = tp.release("a1")
            self.assertTrue(ok)
            # Delete releases across all live endpoints to prevent ghost allocations
            self.assertEqual(
                set(releases),
                {("http://fallback:9100/v1/allocation/release", "a1"),
                 ("http://primary:9100/v1/allocation/release", "a1")},
            )

    def test_maybe_swap_cooled_proxy_handles_none_store_update(self):
        import app

        tp = TetherPoolClient()

        def fake_request(method, url, timeout=12.0, headers=None, **kw):
            if url.startswith("http://primary:9100"):
                raise requests.ConnectionError("primary down")
            if url == "http://fallback:9100/v1/allocation/acquire":
                return _FakeResp(200, _node("f-node", "tokyo", "13.2.2.2"))
            if url.endswith("/v1/allocation/accounts"):
                return _FakeResp(200, [])
            raise AssertionError(f"unexpected {url}")

        acc = {
            "id": "acc-null",
            "proxy": {"server": "http://primary:9101/", "username": "u", "password": "p"},
            "binding": {"node_id": "p", "region": "sg", "endpoint_url": "http://primary:9100"},
        }
        with patch("tetherpool.requests.request", side_effect=fake_request), \
             patch.object(app, "TP", tp), \
             patch.object(app.store, "update_account", return_value=None):
            tp._mark_endpoint_failed("http://primary:9100")
            res = app._maybe_swap_cooled_proxy("acc-null", acc)
        self.assertEqual(res["id"], "acc-null")
        self.assertEqual(res["proxy"]["server"], "http://fallback:9101/")
        self.assertEqual(res["binding"]["endpoint_url"], "http://fallback:9100")


if __name__ == "__main__":
    unittest.main()
